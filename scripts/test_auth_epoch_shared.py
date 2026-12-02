#!/usr/bin/env python3
"""An authorization change made by one app server reaches the others.

A session freezes its authorization set at login so the request path costs no
database work, and the auth epoch is what tells a live session that the set has
moved and must be re-materialized before it serves again. That only works if
every process agrees on the number.

It did not. The epoch was a dict in one process's memory. A write in process A
raised A's counter; B never heard of it and went on serving the set it froze,
for the full lifetime of the session, with nothing anywhere to signal it. The
only signal that crossed a process boundary was the store hook, which DELETES
the user's rows — so the deployment had exactly one cross-process answer to an
authorization change, and it was "sign everyone out". That is why the recipient
of a transferred organization was signed out of a product they were using
because of a change somebody else made: the only mechanism that could reach
them was the one that ended their session.

The epoch now follows the sessions. A store that declares itself
``is_process_shared`` — ``DatabaseSessionStore`` does — holds the counters
itself, and each process keeps a snapshot of what it last read for
``AUTH_EPOCH_LOCAL_TTL_SECONDS`` seconds. A process-local store keeps the map in its own
memory, where it was already complete.

These checks stand two ``SessionAuth`` applications, each over its own
``DatabaseSessionStore`` and its own epoch snapshot, in for two app servers
against one database, and drive real requests through both:

- a role granted through process A is carried by process B's next request, on
  the session B already held, without B ever hearing from A;
- a bare ``bump_auth_epoch`` — the pure "touch" a write authority raises when
  it changes nothing but a default — reaches B the same way, though it is
  raised from a synchronous caller that cannot await;
- B's snapshot really is a snapshot: it is behind until it reads, which is what
  the TTL buys;
- ``end_user_sessions`` still ends the session in BOTH processes, because that
  is the verb that means the credential is finished;
- an organization write that changes a user's access has PUBLISHED the raised
  epoch by the time the call returns, so the other process reads it with no
  wait of any kind;
- and an in-memory store is not made an authority, so a single-process
  application keeps the map it already had.

The last of those is the one the post-commit sink kept getting wrong. Its
``flush`` is an async function and it called the SYNCHRONOUS bump, which exists
for a caller that cannot await: that entry point raises this process's counter
and hands the write to the shared store to the loop as a task. So the mutation
returned announced here and nowhere else, and every other app server went on
serving the authorization set the write had just replaced until the task
happened to run — a window with no bound, since nothing about returning from
the call waits for it.

# hyper-test: db_isolated
"""

import asyncio
import contextlib
from dataclasses import dataclass

from hyperdjango import HyperApp, Response
from hyperdjango.auth import permissions as _permissions
from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.auth.permissions import (
    GenerationChanges,
    LocalAuthEpochs,
    PermissionChecker,
    SharedAuthEpochs,
    bump_auth_epoch,
    end_user_sessions,
    set_auth_epoch_store,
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

# create_org provisions meter accounts, so these tables exist even though
# nothing here records usage.
_METERING_TABLES = (
    "hyper_meter_event_values",
    "hyper_meter_events",
    "hyper_meter_aggregates",
    "hyper_meter_quotas",
    "hyper_meter_accounts",
    "hyper_meter_dimensions",
    "hyper_meters",
)


@contextlib.contextmanager
def as_process(authority):
    """Run the block as the process whose epoch snapshot is ``authority``.

    Two app servers differ in exactly one thing that matters here: each has its
    own snapshot of counters that live in the shared database. Swapping the
    module's authority is what a second process is, from the code's point of
    view.
    """
    previous = _permissions._auth_epochs
    _permissions._auth_epochs = authority
    try:
        yield
    finally:
        _permissions._auth_epochs = previous


def _set_ttl(authority, seconds: float) -> None:
    """Set a shared authority's reuse window; a local one has none to set."""
    if isinstance(authority, SharedAuthEpochs):
        authority.local_ttl_seconds = seconds


@dataclass(slots=True)
class DeferredPublish:
    """The shared store, with its epoch write made slow enough to watch.

    Only ``bump_auth_epochs`` is delayed, and only so that two things a race
    would otherwise blur become separate observations: a caller that AWAITS the
    publish does not return until the store has it, however long that takes,
    while a caller that hands the publish to the loop returns first and leaves
    the store on the old number for as long as the write runs. What another
    process reads in between is the whole question, and this makes the answer
    the same every time the file runs rather than a matter of which coroutine
    the loop resumed first.

    Reads pass straight through: the delay belongs to the write.
    """

    inner: DatabaseSessionStore
    delay: float
    is_process_shared: bool = True
    published: int = 0

    async def bump_auth_epochs(self, user_ids: tuple[int, ...]) -> dict[int, int]:
        await asyncio.sleep(self.delay)
        self.published += 1
        return await self.inner.bump_auth_epochs(user_ids)

    async def read_auth_epochs(self, user_ids: tuple[int, ...]) -> dict[int, int]:
        return await self.inner.read_auth_epochs(user_ids)

    async def read_generation_changes(
        self, since: int, names: tuple[str, ...]
    ) -> GenerationChanges:
        return await self.inner.read_generation_changes(since, names)


async def _fetch_user(user_id: int) -> User | None:
    return await User.objects.filter(id=user_id).first()


def build_app(db, store) -> tuple[HyperApp, SessionAuth]:
    """One "app server": its own store instance over the shared database."""
    app = HyperApp(title="auth-epoch-shared-fixture", debug=False)
    auth = SessionAuth(
        secret="auth-epoch-shared-secret-0123456789",
        store=store,
        verify_auth_hash=False,
        get_user=_fetch_user,
        db=db,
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
        await auth.login_async(response, session, request)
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


def whoami(client: TestClient) -> dict[str, object]:
    return client.get("/whoami").json()


async def _reaches(authority, user_id: int, at_least: int) -> int:
    """Wait, bounded, for ``authority`` to read an epoch of ``at_least``.

    The synchronous bump hands its publish to the running loop, so "has it
    landed" is a question about scheduling rather than about time. Polling a
    read bounds it without asserting a latency: a publish that never happens
    fails the check with the number it did see.
    """
    value = 0
    for _ in range(200):
        value = await authority.read(user_id)
        if value >= at_least:
            return value
        await asyncio.sleep(0.01)
    return value


async def check_write_publishes(db) -> None:
    """A membership write has told the shared store before it returns.

    The organization service announces after COMMIT, through a post-commit
    sink. Every user whose access the mutation changed is "touched" — the auth
    epoch raised, no session ended — and until now that touch went through the
    synchronous entry point, which is the one for a caller that cannot await.
    It raises this process's counter and schedules the write to the shared
    store; the mutation then returns with the change visible here and nowhere
    else.

    ``set_default`` is the smallest write that does only this: choosing which
    of your own memberships you land in changes no role and ends no session, so
    the touch is the entire announcement. The writing process publishes through
    a store whose epoch write is deliberately slow, and the reading process —
    a second authority over the same rows, which is what another app server is
    — reads the moment the call returns, with no sleep and no polling. Handing
    the publish to the loop leaves it still running, so the second process
    reads the number from before the write.
    """
    store = DatabaseSessionStore(max_age=3600)
    # 0.25 s is long enough that a scheduled publish is unambiguously still in
    # flight when the reader asks, and short enough to pay once.
    writer = SharedAuthEpochs(store=DeferredPublish(store, 0.25), local_ttl_seconds=0.0)
    reader = SharedAuthEpochs(store=store, local_ttl_seconds=0.0)

    owner = await User.objects.create(
        username="epoch-write-owner",
        email="epoch-write-owner@example.test",
        password_hash="x",
    )
    member = await User.objects.create(
        username="epoch-write-member",
        email="epoch-write-member@example.test",
        password_hash="x",
    )
    service = OrgService(db, POLICY)
    first = await service.create_org(owner, "epoch-write-one", "Epoch Write One")
    second = await service.create_org(owner, "epoch-write-two", "Epoch Write Two")
    await service.add_member(owner, first, member)
    await service.add_member(owner, second, member)

    before = await reader.read(member.id)
    with as_process(writer):
        await service.set_default(member, second)
    observed = await reader.read(member.id)
    check(
        "the other process reads the raised epoch the instant the write returns",
        observed > before,
        f"read {observed}, and the write left it at {before}",
    )
    check(
        "because the write itself published it, rather than scheduling it",
        writer.store.published >= 1,
        f"{writer.store.published} publishes",
    )
    check(
        "and the writing process is on the same number, not ahead of the store",
        writer.peek(member.id) == observed,
        f"writer {writer.peek(member.id)} vs store {observed}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_session_tables(db=db, drop=True)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        await MeterEngine(db).ensure_tables()

        checker = PermissionChecker(db)
        await checker.create_group("reviewer")
        await checker.create_group("auditor")
        user = await User.objects.create(
            username="epoch-shared", email="epoch@example.test", password_hash="x"
        )

        print("\n── Two app servers, one database ──")
        app_a, auth_a = build_app(db, DatabaseSessionStore(max_age=3600))
        epoch_a = auth_a._epoch_authority
        app_b, auth_b = build_app(db, DatabaseSessionStore(max_age=3600))
        epoch_b = auth_b._epoch_authority

        check(
            "a database session store becomes the epoch authority",
            isinstance(epoch_a, SharedAuthEpochs)
            and isinstance(epoch_b, SharedAuthEpochs),
            f"{type(epoch_a).__name__} / {type(epoch_b).__name__}",
        )
        check(
            "and the two processes hold separate snapshots of it",
            epoch_a is not epoch_b,
        )
        # Stand-ins when the store did not become an authority, so the checks
        # below fail on what they measure rather than on a missing object — and
        # a process holding a map of its own is precisely the defect.
        epoch_a = epoch_a if epoch_a is not None else LocalAuthEpochs()
        epoch_b = epoch_b if epoch_b is not None else LocalAuthEpochs()
        # Read through on every request, so what the checks measure is the
        # shared counter rather than a reuse window.
        _set_ttl(epoch_a, 0.0)
        _set_ttl(epoch_b, 0.0)

        client_a = TestClient(app_a)
        client_b = TestClient(app_b)
        with as_process(epoch_a):
            client_a.post("/_login", json={"username": user.username})
        with as_process(epoch_b):
            client_b.post("/_login", json={"username": user.username})
            check("both sessions authenticate", whoami(client_b)["authenticated"])

        print("\n── A role granted in A is carried by B ──")
        with as_process(epoch_a):
            await checker.grant_role(user.id, "reviewer")
            a_view = whoami(client_a)
        check(
            "the process that made the change carries the new role",
            a_view["authenticated"] and a_view["groups"] == ["reviewer"],
            str(a_view),
        )

        with as_process(epoch_b):
            b_view = whoami(client_b)
        check(
            "and so does the OTHER process, on the session it already held",
            b_view["authenticated"] and b_view["groups"] == ["reviewer"],
            str(b_view),
        )

        print("\n── A bare touch reaches the other process too ──")
        # What a write authority raises when it changes something that ends no
        # session and grants no role — a default organization, say. It is
        # raised from a synchronous caller inside a commit handler.
        await checker.grant_role(user.id, "auditor")
        with as_process(epoch_a):
            before = await epoch_a.read(user.id)
            bump_auth_epoch(user.id)
        reached = await _reaches(epoch_b, user.id, before + 1)
        check(
            "the synchronous bump published to the shared store",
            reached >= before + 1,
            f"process B read {reached}, expected at least {before + 1}",
        )
        with as_process(epoch_b):
            b_view = whoami(client_b)
        check(
            "so B re-materializes and carries both roles",
            b_view["authenticated"] and b_view["groups"] == ["auditor", "reviewer"],
            str(b_view),
        )

        print("\n── The snapshot is a snapshot ──")
        _set_ttl(epoch_b, 3600.0)
        settled = await epoch_b.read(user.id)
        with as_process(epoch_a):
            await checker.revoke_role(user.id, "auditor")
        check(
            "inside its reuse window B has not noticed the change",
            epoch_b.peek(user.id) == settled,
            f"peek={epoch_b.peek(user.id)} settled={settled}",
        )
        _set_ttl(epoch_b, 0.0)
        check(
            "and reads it as soon as the window closes",
            await epoch_b.read(user.id) > settled,
            f"{await epoch_b.read(user.id)} vs {settled}",
        )
        with as_process(epoch_b):
            b_view = whoami(client_b)
        check(
            "the revoked role is gone from B's session",
            b_view["authenticated"] and b_view["groups"] == ["reviewer"],
            str(b_view),
        )

        print("\n── Ending a session still ends it everywhere ──")
        with as_process(epoch_a):
            await end_user_sessions(user.id)
            check(
                "the process that ended them is anonymous",
                not whoami(client_a)["authenticated"],
            )
        with as_process(epoch_b):
            check(
                "and so is the other one",
                not whoami(client_b)["authenticated"],
            )

        print("\n── An organization write publishes before it returns ──")
        await check_write_publishes(db)

        print("\n── A process-local store stays process-local ──")
        auth_a.close()
        auth_b.close()
        installed = set_auth_epoch_store(InMemorySessionStore())
        check(
            "an in-memory store is not made the shared authority",
            installed is None,
        )
        check(
            "and the process keeps the map it already had",
            isinstance(_permissions._auth_epochs, LocalAuthEpochs),
            type(_permissions._auth_epochs).__name__,
        )
    finally:
        _permissions._auth_epochs = LocalAuthEpochs()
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
