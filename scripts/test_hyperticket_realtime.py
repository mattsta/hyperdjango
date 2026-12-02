"""
HyperTicket — realtime and notification tests.

Tests channel setup, broadcast handlers, the platform notifications the help
desk sends (the assignment push on the member's channel, honouring the
member's preference), and the realtime infrastructure; the WebSocket endpoint itself is covered by the
lifecycle e2e suite.

Usage:
    uv run hyper-test hyperticket_realtime
"""

# hyper-test: db_isolated

import asyncio
import sys

from hyperdjango.app import HyperApp
from hyperdjango.database import Database, set_db
from hyperdjango.notifications import (
    Notification,
    install_notifications,
    notification_channel,
    set_preference,
)
from hyperdjango.orgs import Organization, org_context
from hyperdjango.tenancy import TenantKind, TenantRef
from hyperdjango.testkit import hyper_setup, isolated_database_url
from services.hyperticket.members import staff_roster
from services.hyperticket.models import Ticket
from services.hyperticket.notifications import ASSIGNED, notify_assigned
from services.hyperticket.realtime.channels import (
    broadcast_event,
    broadcast_ticket_event,
    dashboard_channel,
    layer,
    team_channel,
    ticket_channel,
)

PASS = 0
FAIL = 0
ERRORS: list[str] = []
DB_URL = isolated_database_url()


def test_true(name: str, condition: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if condition:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name}"
    if detail:
        msg += f" — {detail}"
    print(msg)
    ERRORS.append(msg)
    return False


def test(name: str, got: object, expected: object) -> bool:
    global PASS, FAIL
    if got == expected:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name} — got {got!r}, expected {expected!r}"
    print(msg)
    ERRORS.append(msg)
    return False


async def wait_for(pred, timeout: float = 10.0, interval: float = 0.01) -> bool:
    """Poll ``pred`` until true or the deadline; condition-wait, not sleep.

    Channel delivery is asynchronous, so "was it delivered?" is a condition, not
    a duration. Sleeping a fixed 0.1s and then asserting states a guess about
    how fast the machine is — it holds on a dev box and fails on a loaded 2-core
    runner. The ceiling here only bounds the CPU-starved case: a message that is
    genuinely never delivered still fails the assertion once it elapses.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if pred():
            return True
        await asyncio.sleep(interval)
    return bool(pred())


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    acme = await Organization.objects.filter(slug="acme").first()
    test_true("acme exists", acme is not None)
    if not acme:
        return

    # -----------------------------------------------------------------------
    # 1. Channel naming
    # -----------------------------------------------------------------------
    print("\n--- Channel Naming ---")
    test("ticket channel", ticket_channel(1, 42), "ticket:1:42")
    test("team channel", team_channel(1, 5), "team:1:5")
    test(
        "notification channel",
        notification_channel(10, TenantRef(1, kind=TenantKind.ORGANIZATION)),
        "notifications:org:1:10",
    )
    test("dashboard channel", dashboard_channel(1), "dashboard:1")

    # -----------------------------------------------------------------------
    # 2. Channel pub/sub
    # -----------------------------------------------------------------------
    print("\n--- Channel Pub/Sub ---")
    received_messages: list[dict] = []

    ch_name = ticket_channel(acme.id, 999)
    ch = layer.channel(ch_name)

    def on_msg(msg):
        received_messages.append(msg.data)

    sub_id = ch.subscribe(on_msg)
    test_true("subscribe returns id", sub_id is not None)

    # Publish
    await broadcast_event(ch_name, "test.event", {"hello": "world"})
    # Wait for the delivery itself, then assert the EXACT count: one publish to
    # one subscriber must produce exactly one message, never "more than zero".
    test_true(
        "message received",
        await wait_for(lambda: len(received_messages) >= 1),
        f"received {len(received_messages)}",
    )
    if received_messages:
        test("exactly one message", len(received_messages), 1)
        test("event type", received_messages[0].get("type"), "test.event")
        test("event data", received_messages[0].get("data"), {"hello": "world"})

    ch.unsubscribe(sub_id)

    # -----------------------------------------------------------------------
    # 3. Broadcast ticket event
    # -----------------------------------------------------------------------
    print("\n--- Broadcast Ticket Event ---")
    ticket_msgs: list[dict] = []
    dash_msgs: list[dict] = []

    t_ch = layer.channel(ticket_channel(acme.id, 1))
    d_ch = layer.channel(dashboard_channel(acme.id))

    t_sub = t_ch.subscribe(lambda m: ticket_msgs.append(m.data))
    d_sub = d_ch.subscribe(lambda m: dash_msgs.append(m.data))

    await broadcast_ticket_event(
        tenant_id=acme.id,
        ticket_id=1,
        event="ticket.created",
        data={"id": 1, "title": "Test"},
        team_id=0,
    )
    # One broadcast fans out to both channels; wait for both deliveries, then
    # assert the exact per-channel count rather than "more than zero".
    delivered = await wait_for(
        lambda: len(ticket_msgs) >= 1 and len(dash_msgs) >= 1,
    )
    test_true(
        "ticket + dashboard channels received",
        delivered,
        f"ticket={len(ticket_msgs)} dashboard={len(dash_msgs)}",
    )
    test("ticket channel received exactly one", len(ticket_msgs), 1)
    test("dashboard channel received exactly one", len(dash_msgs), 1)

    t_ch.unsubscribe(t_sub)
    d_ch.unsubscribe(d_sub)

    # -----------------------------------------------------------------------
    # 4. Assignment notification, by the member's preference
    # -----------------------------------------------------------------------
    print("\n--- Assignment Notification ---")
    install_notifications(HyperApp(), layer=layer, routes=False)
    roster = await staff_roster(acme.id)
    test_true("acme has staff to notify", len(roster) > 0)
    notif_msgs: list[dict] = []
    with org_context(acme.id) as org:
        ticket = await Ticket.objects.first()
        agent = roster[0] if roster else None
        if ticket and agent:
            n_ch = layer.channel(notification_channel(agent.id, org))
            n_sub = n_ch.subscribe(lambda m: notif_msgs.append(m.data))
            mine = Notification.objects.filter(
                recipient_id=agent.id, kind=ASSIGNED.name
            )
            # The seed's assigned tickets already told the member about them.
            before = await mine.count()
            await notify_assigned(ticket, agent.id)
            test_true(
                "the assignee's socket channel hears the assignment",
                await wait_for(lambda: len(notif_msgs) >= 1),
                f"received {len(notif_msgs)}",
            )
            test("exactly one push", len(notif_msgs), 1)
            if notif_msgs:
                pushed = notif_msgs[0]["notification"]
                test("the push is the assignment kind", pushed["kind"], ASSIGNED.name)
                test(
                    "it names the ticket",
                    pushed["target"],
                    {"type": "ticket", "id": ticket.id},
                )
            row = await mine.order_by("-id").first()
            test_true(
                "the assignment is in the member's inbox",
                row is not None and await mine.count() == before + 1,
            )
            test(
                "the row belongs to the organization",
                row.tenant_id if row else None,
                acme.id,
            )

            # The member turns the socket push off for assignments.
            await set_preference(
                agent.id, ASSIGNED.name, in_app=True, email=False, realtime=False
            )
            await notify_assigned(ticket, agent.id)
            test(
                "a preference without the push still keeps the row",
                await mine.count(),
                before + 2,
            )
            test("... and pushes nothing", len(notif_msgs), 1)
            n_ch.unsubscribe(n_sub)

    # -----------------------------------------------------------------------
    # 7. Channel isolation between tenants
    # -----------------------------------------------------------------------
    print("\n--- Tenant Channel Isolation ---")
    acme_msgs: list[dict] = []
    globex_msgs: list[dict] = []

    globex = await Organization.objects.filter(slug="globex").first()
    test_true("globex exists", globex is not None)

    if globex:
        a_ch = layer.channel(dashboard_channel(acme.id))
        g_ch = layer.channel(dashboard_channel(globex.id))

        a_sub = a_ch.subscribe(lambda m: acme_msgs.append(m.data))
        g_sub = g_ch.subscribe(lambda m: globex_msgs.append(m.data))

        # Broadcast to acme only
        await broadcast_event(dashboard_channel(acme.id), "test", {"org": "acme"})
        # Wait for the acme delivery — that observation is what makes the
        # isolation claim meaningful. There was exactly ONE publish, so a
        # cross-tenant leak would show up as this message landing in globex; the
        # isolation check needs no window of its own, only the knowledge that
        # the publish has already been delivered somewhere.
        test_true(
            "acme dashboard got message",
            await wait_for(lambda: len(acme_msgs) >= 1),
            f"acme={len(acme_msgs)}",
        )
        test("acme dashboard got exactly one", len(acme_msgs), 1)
        test("globex dashboard isolated", len(globex_msgs), 0)

        a_ch.unsubscribe(a_sub)
        g_ch.unsubscribe(g_sub)

    await db.disconnect()


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperTicket — realtime and notification tests")
    print("=" * 60)

    print("\nSetting up database...")
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    print("Setup complete.")

    asyncio.run(run_tests())

    print(f"\n{'=' * 60}")
    total = PASS + FAIL
    print(f"HyperTicket Realtime: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print(f"{'=' * 60}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
