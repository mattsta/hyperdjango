"""``notify`` fans one notification out by each recipient's preferences.

# hyper-test: db_isolated

What was wrong. Two services each held half of one feature. The forum kept an
inbox (its own table, read flag and unread badge) with no way to choose how a
notification reached anyone; the help desk kept per-event channel preferences
(its own table) with no inbox for "in-app" to mean, an email path that read
the preference but was never called, and a mention notifier that was never
wired in. The platform's ``realtime.NotificationManager`` was a third inbox,
held in one process's memory: a restart emptied it and a second server
process never saw it.

What the platform does now. ``hyperdjango.notifications`` is the feature
once: a ``Notification`` row per thing a user was told, a
``NotificationPreference`` per user, tenant and kind, and ``notify()``, which
resolves each recipient's deliveries (their preference, else the kind's
defaults, narrowed to what the application offers) and writes the inbox row,
publishes on the recipient's channel and writes the email as a message (hyperdjango.messaging) — all riding the
caller's transaction.

What this proves, against a live database: a recipient with no preference
gets the kind's defaults, one who chose email-only gets exactly an email and
no row, and the actor gets nothing; a preference for a delivery the
application does not offer is refused by name; the realtime push of a
notification written inside a transaction is not delivered before COMMIT, is
delivered after it, and is never delivered when the transaction rolls back
(and the row goes with it); the email is a message delivery to the recipient's VERIFIED email contact method (an unverified ``User.email`` is never mailed; offering email before messaging is installed is refused) when ``notify``
returns and nothing has been sent, and messaging's started worker sends it to that
address; the unread count follows mark-one and mark-all, never
counts another user's or another tenant's rows (an organization and a plain
tenant sharing an id each see only their own rows, preferences and channel —
the kind is stored beside the id), and the query it runs is
answered by the partial unread index; retention deletes rows older than
``NOTIFICATION_RETENTION_DAYS`` and keeps the rest.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.audit import EntityRef
from hyperdjango.auth.user import User
from hyperdjango.channels import InMemoryChannelLayer, Message
from hyperdjango.database import Database, set_db
from hyperdjango.jobs import schema as jobs_schema
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.mail import clear_outbox, configure_mail, get_outbox
from hyperdjango.messaging import (
    EMAIL_CHANNEL,
    ContactMethod,
    DeliveryState,
    MessageAttempt,
    MessageDelivery,
    MessagingNotInstalled,
    add_contact,
    confirm_verification,
    deliver_message,
    install_messaging,
    start_verification,
)
from hyperdjango.models import create_table_for_model
from hyperdjango.notifications import (
    Delivery,
    Notification,
    NotificationKind,
    NotificationPreference,
    install_notifications,
    mark_all_read,
    mark_read,
    notification_channel,
    notify,
    preferences_for,
    register_kind,
    set_preference,
    unread_count,
)
from hyperdjango.retention import expire
from hyperdjango.tenantref import TenantKind, TenantRef, tenant_context
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

KIND = "test.reply"
MAIL_KIND = "test.assigned"


async def _fanout(alice: User, bob: User, carol: User) -> None:
    await set_preference(bob.id, KIND, in_app=False, email=True, realtime=False)
    fan = await notify(
        [alice.id, bob.id, carol.id],
        KIND,
        actor_id=carol.id,
        target=EntityRef("comment", 7),
        message="carol replied",
        data={"post_id": 3},
    )
    check(
        "a recipient with no preference gets the kind's in-app default",
        [r.recipient_id for r in fan.rows] == [alice.id],
        f"{[r.recipient_id for r in fan.rows]}",
    )
    check("... and its realtime default", fan.realtime == (alice.id,), f"{fan}")
    check("the one who chose email-only is mailed", fan.email == (bob.id,), f"{fan}")
    stored = await Notification.objects.filter(recipient_id=alice.id).first()
    check(
        "the row keeps kind, actor, target and data",
        stored is not None
        and stored.kind == KIND
        and stored.actor_id == carol.id
        and stored.target == EntityRef("comment", 7)
        and stored.data == {"post_id": 3}
        and stored.read_at is None,
    )
    check(
        "the email-only recipient has no inbox row",
        await Notification.objects.filter(recipient_id=bob.id).count() == 0,
    )
    check(
        "the actor is not told about their own action",
        await Notification.objects.filter(recipient_id=carol.id).count() == 0,
    )
    prefs = {p.kind: p for p in await preferences_for(bob.id)}
    check(
        "the preferences list every kind, chosen or defaulted",
        prefs[KIND].chosen
        and prefs[KIND].email
        and not prefs[KIND].in_app
        and not prefs[MAIL_KIND].chosen,
    )


async def _unoffered(alice: User) -> None:
    app = HyperApp()
    install_notifications(app, routes=False)
    refused = ""
    try:
        await set_preference(alice.id, KIND, in_app=True, email=True, realtime=False)
    except ValueError as exc:
        refused = str(exc)
    check(
        "turning on a delivery the application does not offer is refused by name",
        "email" in refused,
        refused,
    )
    fan = await notify(alice.id, MAIL_KIND, message="no email here")
    check(
        "a kind whose default includes email sends none when email is not offered",
        fan.email == () and len(fan.rows) == 1,
        f"{fan}",
    )


async def _after_commit(db: Database, layer: InMemoryChannelLayer, alice: User) -> None:
    heard: list[Message] = []
    channel = layer.channel(notification_channel(alice.id))
    sub = channel.subscribe(heard.append)
    try:
        async with db.transaction():
            fan = await notify(alice.id, KIND, message="inside")
            check("the row is written inside the transaction", len(fan.rows) == 1)
            check("nothing is pushed before COMMIT", heard == [], f"{heard}")
        await await_until(lambda: len(heard) == 1, 10.0, desc="push after commit")
        data = heard[0].data
        check(
            "after COMMIT the push carries the stored notification",
            isinstance(data, dict)
            and data["type"] == "notification"
            and data["notification"]["id"] == fan.rows[0].id,
            f"{data}",
        )
        try:
            async with db.transaction():
                doomed = await notify(alice.id, KIND, message="doomed")
                raise LookupError("roll back")
        except LookupError:
            pass
        check("a rolled-back notification is never pushed", len(heard) == 1)
        check(
            "... and its row goes with the transaction",
            await Notification.objects.filter(id=doomed.rows[0].id).count() == 0,
        )
    finally:
        channel.unsubscribe(sub)


async def _verify_email(db: Database, user: User) -> None:
    """``user`` adds their email as a contact method and confirms the code
    mailed to it (the delivery sent here, not by the queue's workers)."""
    contact = await add_contact(user.id, EMAIL_CHANNEL, user.email, db=db)
    delivery = await start_verification(contact.id, db=db)
    await deliver_message(delivery.id)
    mailed = [m for m in get_outbox() if m.recipients == [user.email]]
    code = mailed[-1].body.split(" is ")[1][:6]
    assert await confirm_verification(contact.id, code, db=db)
    clear_outbox()


async def _email(queue: JobQueue, bob: User, carol: User) -> None:
    clear_outbox()
    fan = await notify(
        [bob.id, carol.id], MAIL_KIND, message="Ticket 9 is yours", body="Body"
    )
    check(
        "the email goes to the recipient with a verified address; an "
        "unverified User.email is never mailed",
        fan.email == (bob.id,),
        f"{fan}",
    )
    check("nothing is sent inline on the call", get_outbox() == [])
    rows = (
        await MessageDelivery.objects.filter(purpose__in=[KIND, MAIL_KIND])
        .order_by("id")
        .all()
    )
    made = [[r.user_id, r.purpose, r.address, r.subject, r.body] for r in rows]
    check(
        "each email is a message delivery (hyperdjango.messaging): the reply "
        "bob chose email for, and this, to his verified address",
        made
        == [
            [bob.id, KIND, bob.email, "carol replied", "carol replied"],
            [bob.id, MAIL_KIND, bob.email, "Ticket 9 is yours", "Body"],
        ],
        f"{made}",
    )
    queue.start()
    try:
        await await_until(
            lambda: sum(1 for m in get_outbox() if m.recipients == [bob.email]) == 2,
            20.0,
            desc="emails sent",
        )
        await await_until(
            lambda: _all_sent(rows), 20.0, desc="deliveries recorded as sent"
        )
    finally:
        queue.stop()
    # The backend prefixes the site's EMAIL_SUBJECT_PREFIX.
    sent = [m for m in get_outbox() if m.subject.endswith("Ticket 9 is yours")]
    check(
        "messaging's worker sends it to the verified address",
        len(sent) == 1 and sent[0].recipients == [bob.email] and sent[0].body == "Body",
        f"{[m.subject for m in get_outbox()]}",
    )


async def _all_sent(rows: list[MessageDelivery]) -> bool:
    states = await (
        MessageDelivery.objects.filter(id__in=[r.id for r in rows])
        .values_list("state", flat=True)
        .all()
    )
    return all(state == DeliveryState.SENT.value for state in states)


async def _unread(db: Database, alice: User, bob: User) -> None:
    before = await unread_count(alice.id)
    bob_before = await unread_count(bob.id)
    first = await notify(alice.id, KIND, message="one")
    await notify(alice.id, KIND, message="two")
    await notify(bob.id, "test.inbox", message="bob's")
    check("each new notification is unread", await unread_count(alice.id) == before + 2)
    check("marking one read counts it out", await mark_read(alice.id, first.rows[0].id))
    check("... once", not await mark_read(alice.id, first.rows[0].id))
    check("another user cannot mark it", not await mark_read(bob.id, first.rows[0].id))
    check("the count follows", await unread_count(alice.id) == before + 1)
    marked = await mark_all_read(alice.id)
    check("mark-all marks the rest", marked == before + 1, f"{marked}")
    check("nothing is unread after mark-all", await unread_count(alice.id) == 0)
    check(
        "another user's count is untouched",
        await unread_count(bob.id) == bob_before + 1,
    )

    with tenant_context(tenant_id=41):
        await notify(alice.id, KIND, message="in org 41")
        check(
            "inside a tenant the count is the tenant's",
            await unread_count(alice.id) == 1,
        )
    with tenant_context(tenant_id=42):
        check("another tenant sees none of it", await unread_count(alice.id) == 0)

    compiled = (
        Notification.objects.filter(recipient_id=alice.id, read_at__isnull=True)
        .values("id")
        .to_sql()
    )
    async with db.transaction():
        await db.execute("SET LOCAL enable_seqscan = off")
        plan = await db.query_tuples("EXPLAIN " + compiled.sql, *compiled.params)
    text = "\n".join(str(row[0]) for row in plan)
    check(
        "the unread query is answered by the partial unread index",
        "idx_notifications_unread" in text,
        text,
    )


async def _two_id_spaces(
    db: Database, layer: InMemoryChannelLayer, alice: User
) -> None:
    """One id, two id spaces: organization 51 and plain tenant 51 each tell
    alice something. Each sees only its own row, its own preference and its
    own channel; the writer stores the kind beside the id."""
    org = TenantRef(51, kind=TenantKind.ORGANIZATION)
    plain = TenantRef(51)
    heard: dict[str, list[Message]] = {"org": [], "plain": []}
    org_channel = layer.channel(notification_channel(alice.id, org))
    plain_channel = layer.channel(notification_channel(alice.id, plain))
    org_sub = org_channel.subscribe(heard["org"].append)
    plain_sub = plain_channel.subscribe(heard["plain"].append)
    try:
        with tenant_context(51, kind=TenantKind.ORGANIZATION):
            await set_preference(
                alice.id, KIND, in_app=True, email=False, realtime=True
            )
            org_fan = await notify(alice.id, KIND, message="from the org")
        with tenant_context(51):
            await set_preference(
                alice.id, KIND, in_app=True, email=False, realtime=False
            )
            plain_fan = await notify(alice.id, KIND, message="from the tenant")
        await await_until(
            lambda: bool(heard["org"]), 5.0, desc="the organization's push arrives"
        )
    finally:
        org_channel.unsubscribe(org_sub)
        plain_channel.unsubscribe(plain_sub)
    pushed = {
        name: [m.data["notification"]["message"] for m in messages]
        for name, messages in heard.items()
    }
    stored = {
        row["message"]: (row["tenant_kind"], row["tenant_id"])
        for row in await db.query(
            "SELECT message, tenant_kind, tenant_id FROM hyper_notifications "
            "WHERE id = ANY($1)",
            [org_fan.rows[0].id, plain_fan.rows[0].id],
        )
    }
    check(
        "the writer stores the active tenant's kind beside its id",
        stored == {"from the org": ("org", 51), "from the tenant": ("tenant", 51)},
        repr(stored),
    )
    with tenant_context(51, kind=TenantKind.ORGANIZATION):
        org_count = await unread_count(alice.id)
        org_prefs = {p.kind: p for p in await preferences_for(alice.id)}
    with tenant_context(51):
        plain_count = await unread_count(alice.id)
        plain_prefs = {p.kind: p for p in await preferences_for(alice.id)}
    check(
        "each sees one unread row, its own: the organization's inbox is not "
        "the plain tenant's with the same id",
        org_count == 1 and plain_count == 1,
        f"org {org_count}, plain {plain_count}",
    )
    check(
        "each keeps its own preference (realtime on for the organization, off "
        "for the plain tenant)",
        org_prefs[KIND].realtime and not plain_prefs[KIND].realtime,
        repr((org_prefs[KIND], plain_prefs[KIND])),
    )
    check(
        "the push goes to the organization's channel only, named by kind and id",
        pushed == {"org": ["from the org"], "plain": []}
        and notification_channel(alice.id, org) == f"notifications:org:51:{alice.id}",
        repr(pushed),
    )


async def _retention(db: Database, alice: User) -> None:
    old = await notify(alice.id, KIND, message="old")
    fresh = await notify(alice.id, KIND, message="fresh")
    await db.execute(
        "UPDATE hyper_notifications SET created_at = $1 WHERE id = $2",
        datetime.now(UTC) - timedelta(days=31),
        old.rows[0].id,
    )
    with override_setting("NOTIFICATION_RETENTION_DAYS", 30):
        await expire(Notification)
    check(
        "a notification past the window is deleted",
        await Notification.objects.filter(id=old.rows[0].id).count() == 0,
    )
    check(
        "a notification inside the window is kept",
        await Notification.objects.filter(id=fresh.rows[0].id).count() == 1,
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    configure_mail(backend="memory")
    register_kind(NotificationKind(KIND, "Replies"))
    register_kind(
        NotificationKind("test.inbox", "Inbox only", frozenset({Delivery.IN_APP}))
    )
    register_kind(
        NotificationKind(
            MAIL_KIND,
            "Assignments",
            frozenset({Delivery.IN_APP, Delivery.EMAIL}),
        )
    )
    try:
        for model in (
            User,
            Notification,
            NotificationPreference,
            ContactMethod,
            MessageDelivery,
            MessageAttempt,
        ):
            await create_table_for_model(model, db=db, drop=True)
        # the job engine's tables, functions and triggers, as hyper setup makes them
        await jobs_schema.install(db)
        alice = await User(username="nt-alice", email="alice@example.test").save()
        bob = await User(username="nt-bob", email="bob@example.test").save()
        carol = await User(username="nt-carol", email="carol@example.test").save()

        layer = InMemoryChannelLayer()
        refused = ""
        try:
            install_notifications(HyperApp(), layer=layer, email=True, routes=False)
        except MessagingNotInstalled as exc:
            refused = str(exc)
        check(
            "offering email before messaging is installed is refused by name",
            "install_messaging" in refused,
            refused,
        )
        queue = JobQueue(
            db, name="notifications-test", workers=1, poll_interval_seconds=0.05
        )
        install_messaging(queue)
        install_notifications(HyperApp(), layer=layer, email=True, routes=False)
        await _verify_email(db, bob)

        await _fanout(alice, bob, carol)
        await _after_commit(db, layer, alice)
        await _email(queue, bob, carol)
        await _unread(db, alice, bob)
        await _two_id_spaces(db, layer, alice)
        await _retention(db, alice)
        await _unoffered(alice)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
