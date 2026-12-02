"""``record_activity`` keeps one typed activity trail for every service.

# hyper-test: db_isolated

What was wrong. Services kept their own trails of the same shape — an
organization's audit log, a ticket's activity timeline — each with its own
table, its own writer and its own idea of who acted: the multi-tenant service
stored its change set as ``json.dumps`` text and resolved "the member who
minted this API key" by hand, the help-desk wrote its detail as an f-string
until a filename's quote reshaped the document. Nothing kept a generic writer
(an admin form, a fixture load, a set-based update) from rewriting history.

What the platform does now. ``hyperdjango.audit.ActivityEvent`` is the trail:
actor (a foreign key to ``hyper_users``) and how it was established, verb,
target, outcome, a JSONB ``detail``, the tenant, and the request's id and
client IP. ``record_activity`` is its one writer (``Meta.write_authority``),
and ``actor_of(request)`` is how a request names its actor.

What this proves, against a live database: a session request's event names
its user with ``via=session``; an API-key request's names the member who
minted the key with ``via=api_key``, and a key no member minted acts as
nobody; an anonymous request and no request at all record ``via=system``
with no actor; the request id and client IP are kept; a detail whose values
carry quotes, braces and nesting reads back equal; the active tenant scopes
the row and the reads (another tenant's context sees none of it); a
transaction that rolls back takes its event with it; the set-based ORM verbs
are refused on the table; deleting the actor's account keeps the event with
no actor.

The target key and the actor's name: every key an ``EntityRef`` takes (an
int, a text key, a composite key) has one spelling and ``from_key`` reads it
back with its type, a key with none (a bool, a float, an empty text, a
one-part or float-part composite, an integer part past 2**53, an over-long
key) is refused, and a non-canonical stored text is refused; ``int_id``
refuses a non-integer key. Every event snapshots the actor's name: a
session's user, an account named by id alone (looked up), a system label;
an id naming no account is refused before the INSERT. ``tenant=None``
records outside every tenant, and ``record_activities`` writes a set.
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import (
    ActivityEvent,
    ActivityRecord,
    Actor,
    ActorVia,
    EntityRef,
    Outcome,
    activity_by,
    activity_for,
    actor_of,
    record_activities,
    record_activity,
)
from hyperdjango.auth.user import AnonymousUser, User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Q
from hyperdjango.models import create_table_for_model
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.request import Request
from hyperdjango.retention import purge
from hyperdjango.tenantref import TenantKey, TenantKind, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import WriteAuthorityError

DB_URL = isolated_database_url()


def _request(
    user: User | AnonymousUser | None, principal: OrgPrincipal | None = None
) -> Request:
    return Request(
        method="POST",
        path="/things",
        headers={"x-forwarded-for": "198.51.100.7"},
        request_id="req-abc",
        user=user,
        api_principal=principal,
    )


async def _actors(alice: User, bob: User) -> None:
    session = actor_of(_request(alice))
    check("a session request acts as its user", session.id == alice.id)
    check("... established by session", session.via is ActorVia.SESSION)

    minted = OrgPrincipal(org_id=1, user_id=bob.id, scopes=frozenset(), via="api_key")
    keyed = actor_of(_request(alice, minted))
    check(
        "an API-key request acts as the member who minted the key",
        keyed.id == bob.id and keyed.via is ActorVia.API_KEY,
    )
    orphan = OrgPrincipal(org_id=1, user_id=None, scopes=frozenset(), via="api_key")
    nobody = actor_of(_request(alice, orphan))
    check(
        "a key no member minted acts as nobody",
        nobody.id is None and nobody.via is ActorVia.API_KEY,
    )
    anon = actor_of(_request(AnonymousUser()))
    check(
        "an anonymous request acts as nobody, via system",
        anon.id is None and anon.via is ActorVia.SYSTEM,
    )


async def _record_and_read(db: Database, alice: User) -> None:
    detail = {
        "filename": 'a"b}{c.txt',
        "nested": {"old": [1, 2], "new": None},
        "ok": True,
    }
    with tenant_context(tenant_id=11):
        event = await record_activity(
            "attachment_added",
            EntityRef("ticket", 42),
            request=_request(alice),
            actor_role="agent",
            detail=detail,
        )
        stored = await ActivityEvent.objects.filter(id=event.id).first()
        check("the event is stored", stored is not None)
        check("detail reads back equal", stored.detail == detail, f"{stored.detail!r}")
        check("the tenant is the active one", stored.tenant_id == 11)
        check("the actor is the session user", stored.actor_id == alice.id)
        check("via is session", stored.via is ActorVia.SESSION)
        check("the role is kept", stored.actor_role == "agent")
        check("the outcome defaults to ok", stored.outcome is Outcome.OK)
        check("the request id is kept", stored.request_id == "req-abc")
        check("a client IP is kept", stored.client_ip != "", stored.client_ip)
        history = await activity_for(EntityRef("ticket", 42))
        check(
            "activity_for returns the target's events",
            [e.id for e in history] == [event.id],
        )
        mine = await activity_by(alice.id)
        check(
            "activity_by returns the actor's events", event.id in [e.id for e in mine]
        )

    with tenant_context(tenant_id=12):
        other = await activity_for(EntityRef("ticket", 42))
        check("another tenant's context sees none of it", other == [], f"{other}")

    system = await record_activity("nightly_close", EntityRef("ticket", 43))
    check(
        "no request records the system as actor",
        system.actor_id is None and system.via is ActorVia.SYSTEM,
    )
    check(
        "outside a tenant the row has none",
        system.tenant_id is None and system.tenant_kind is None,
    )

    try:
        async with db.transaction():
            await record_activity("doomed", EntityRef("ticket", 44))
            raise LookupError("roll back")
    except LookupError:
        pass
    gone = await ActivityEvent.objects.filter(verb="doomed").count()
    check("a rolled-back transaction takes its event with it", gone == 0)


async def _two_id_spaces(db: Database) -> None:
    """One id, two id spaces: an organization 21 and a plain tenant 21 each
    record an event; each reads only its own, and a retention purge by kind
    and id leaves the other's."""
    with tenant_context(21, kind=TenantKind.ORGANIZATION):
        org_event = await record_activity("org_thing", EntityRef("ticket", 50))
    with tenant_context(21):
        plain_event = await record_activity("plain_thing", EntityRef("ticket", 50))
    stored = {
        row["verb"]: (row["tenant_kind"], row["tenant_id"])
        for row in await db.query(
            "SELECT verb, tenant_kind, tenant_id FROM hyper_activity_events "
            "WHERE id = ANY($1)",
            [org_event.id, plain_event.id],
        )
    }
    check(
        "the writer stores the active tenant's kind beside its id",
        stored == {"org_thing": ("org", 21), "plain_thing": ("tenant", 21)},
        repr(stored),
    )
    with tenant_context(21, kind=TenantKind.ORGANIZATION):
        org_sees = [e.verb for e in await activity_for(EntityRef("ticket", 50))]
    with tenant_context(21):
        plain_sees = [e.verb for e in await activity_for(EntityRef("ticket", 50))]
    check(
        "each reads only its own kind's events: the organization's trail is "
        "not the plain tenant's with the same id",
        org_sees == ["org_thing"] and plain_sees == ["plain_thing"],
        repr((org_sees, plain_sees)),
    )
    refused = False
    with tenant_context(21):
        try:
            await record_activity(
                "x",
                EntityRef("ticket", 50),
                tenant=TenantKey.org(21),
            )
        except ValueError:
            refused = True
    check(
        "inside a plain tenant, naming the organization with the same id is "
        "refused: an event is recorded in the active tenant",
        refused,
    )
    operator = await record_activity(
        "operator_thing",
        EntityRef("ticket", 51),
        tenant=TenantKey.org(21),
    )
    check(
        "outside any tenant, an operator names the tenant by its reference",
        (operator.tenant_kind, operator.tenant_id) == (TenantKind.ORGANIZATION, 21),
        repr((operator.tenant_kind, operator.tenant_id)),
    )
    removed = await purge(
        ActivityEvent,
        before=utc_now() + timedelta(days=1),
        where=Q(tenant_kind=TenantKind.ORGANIZATION, tenant_id=21),
        db=db,
    )
    left = sorted(
        e.verb
        for e in await ActivityEvent.objects.filter(
            id__in=[org_event.id, plain_event.id, operator.id]
        ).all()
    )
    check(
        "a purge by kind and id takes the organization's events and leaves the "
        "plain tenant's with the same id",
        removed == 2 and left == ["plain_thing"],
        f"removed {removed}, left {left}",
    )


async def _refusals(alice: User) -> None:
    refused_delete = False
    try:
        await ActivityEvent.objects.filter(actor_id=alice.id).delete()
    except WriteAuthorityError:
        refused_delete = True
    check("a set-based delete of the trail is refused", refused_delete)

    refused_update = False
    try:
        await ActivityEvent.objects.filter(actor_id=alice.id).update(verb="x")
    except WriteAuthorityError:
        refused_update = True
    check("a set-based update of the trail is refused", refused_update)

    for bad in (True, 4.2, "", (), (7,), (1.5, 2), ("a", 2**60), "x" * 600):
        try:
            EntityRef("ticket", bad)
            refused = False
        except TypeError, ValueError:
            refused = True
        check(f"EntityRef refuses key {bad!r:.40}", refused)


def _key_spellings() -> None:
    """Every key has one spelling, and from_key reads each back as written."""
    spelled = {
        42: "42",
        -7: "-7",
        "abc": "abc",
        "042": "042",
        "42": '"42"',
        "-7": '"-7"',
        "[x": '"[x"',
        '"q"': '"\\"q\\""',
        "tab\there": '"tab\\there"',
        ("post", 17): '["post",17]',
        ("a", "b", 3): '["a","b",3]',
    }
    for value, key in spelled.items():
        ref = EntityRef("thing", value)
        check(f"EntityRef key {value!r} spells {key!r}", ref.key == key, ref.key)
        back = EntityRef.from_key("thing", key)
        check(
            f"from_key({key!r}) reads back {value!r} with its type",
            back.id == value and type(back.id) is type(value),
            repr(back.id),
        )
    for text in ('"abc"', "[7]", '["a"]', '"42x"'):
        try:
            EntityRef.from_key("thing", text)
            refused = False
        except ValueError:
            refused = True
        check(f"from_key refuses the non-canonical {text!r}", refused)
    check("an integer key's int_id is the id", EntityRef("t", 5).int_id == 5)
    try:
        EntityRef("t", ("a", 1)).int_id
        refused = False
    except TypeError:
        refused = True
    check("int_id refuses a composite key by name", refused)


async def _actor_names(alice: User, bob: User) -> None:
    """The event keeps the name the actor acted under, as it was then."""
    by_session = await record_activity(
        "renamed_later", EntityRef("project", 8), request=_request(alice)
    )
    check(
        "a session event snapshots the user's name",
        by_session.actor_username == alice.username,
        by_session.actor_username,
    )
    by_id = await record_activity(
        "by_id", EntityRef("project", 8), actor=Actor(id=bob.id, via=ActorVia.CLI)
    )
    check(
        "an actor named by id alone gets its account's current name",
        by_id.actor_username == bob.username and by_id.via is ActorVia.CLI,
        by_id.actor_username,
    )
    labelled = await record_activity(
        "billing_run",
        EntityRef("project", 8),
        actor=Actor(id=None, via=ActorVia.SYSTEM, username="system:billing"),
    )
    check(
        "an actor that is no account keeps its label",
        labelled.actor_id is None and labelled.actor_username == "system:billing",
    )
    try:
        await record_activity(
            "ghost", EntityRef("project", 8), actor=Actor(9_999_999, ActorVia.SESSION)
        )
        refused = False
    except ValueError:
        refused = True
    check("an actor id that names no account is refused before the INSERT", refused)

    with tenant_context(tenant_id=13):
        outside = await record_activity(
            "site_wide", EntityRef("project", 8), tenant=None
        )
    check(
        "tenant=None records outside every tenant, even inside one",
        outside.tenant_id is None and outside.tenant_kind is None,
    )
    written = await record_activities(
        [
            ActivityRecord("bulk_a", EntityRef("project", 9)),
            ActivityRecord("bulk_b", EntityRef("project", ("x", 1)), {"n": 1}),
        ],
        actor=Actor(id=alice.id, via=ActorVia.SESSION),
    )
    outside_reads = [e.verb for e in await activity_for(EntityRef("project", 9))]
    check(
        "outside every tenant activity_for reads the rows outside one",
        outside_reads == ["bulk_a"],
        repr(outside_reads),
    )
    rows = await ActivityEvent.objects.filter(verb__in=["bulk_a", "bulk_b"]).all()
    check(
        "record_activities writes every record, each with the actor's name",
        written == 2
        and sorted((r.verb, r.target_id, r.actor_username) for r in rows)
        == [
            ("bulk_a", "9", alice.username),
            ("bulk_b", '["x",1]', alice.username),
        ],
        repr([(r.verb, r.target_id, r.actor_username) for r in rows]),
    )


async def _actor_gone(bob: User) -> None:
    event = await record_activity(
        "create", EntityRef("project", 7), request=_request(bob)
    )
    await bob.delete()
    stored = await ActivityEvent.objects.filter(id=event.id).first()
    check(
        "deleting the account keeps the event with no actor",
        stored is not None and stored.actor_id is None,
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await create_table_for_model(User, db=db, drop=True)
        await create_table_for_model(ActivityEvent, db=db, drop=True)
        alice = await User(username="ae-alice", email="alice@example.test").save()
        bob = await User(username="ae-bob", email="bob@example.test").save()
        await _actors(alice, bob)
        await _record_and_read(db, alice)
        await _two_id_spaces(db)
        await _refusals(alice)
        _key_spellings()
        await _actor_names(alice, bob)
        await _actor_gone(bob)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
