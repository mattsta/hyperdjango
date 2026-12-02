"""
WebSocket endpoint — /ws/connect with session auth.

Agents connect to receive live updates for their organization: their personal
notification feed and the dashboard always, plus ticket and team channels
named in the query string (``?ticket_id=7&team_id=2``) or subscribed later
with a ``{"type": "subscribe_ticket", "ticket_id": 7}`` frame.

Delivery is the platform's ``ChannelBridge`` pumped by ``ws_pump``: channel
messages published on any thread reach this socket's loop without a thread
parked per connection, a slow client drops the oldest queued update, and the
socket closing takes every subscription with it.
"""

from urllib.parse import parse_qs

from hyperdjango.channels import ChannelBridge, error_frame, ws_frame, ws_pump
from hyperdjango.guard import Require, websocket_upgrade_guard
from hyperdjango.notifications import notification_channel
from hyperdjango.tenancy import TenantKind, TenantRef
from hyperdjango.types import JSONValue

from .channels import (
    dashboard_channel,
    layer,
    team_channel,
    ticket_channel,
)

#: Ticket plus team channels one socket may add to its two standing ones.
MAX_EXTRA_SUBSCRIPTIONS = 20

#: Updates queued for a socket that is not reading; past it the oldest go.
SOCKET_QUEUE = 1000


def _ids(values: list[str], name: str) -> list[int]:
    """The positive integer ids in ``values``; anything else is refused by name."""
    ids: list[int] = []
    for raw in values:
        if not raw.isascii() or not raw.isdigit() or int(raw) <= 0:
            raise ValueError(f"{name} must be a positive integer, got {raw!r}")
        ids.append(int(raw))
    return ids


def register_ws_endpoint(app, auth):
    """Register the WebSocket endpoint on the app.

    Called from app.py after app and auth are created.
    """

    @app.websocket(
        "/ws/connect", guard=websocket_upgrade_guard(auth, Require.authenticated())
    )
    async def ws_connect(ws):
        """WebSocket handler for agent live updates."""
        # The upgrade guard refused an unauthenticated upgrade with an HTTP
        # status before any 101, and set ws.user on the one it admitted.
        user = ws.user
        user_id = user.id
        # The organization is the session's ACTIVE one: no organization claim
        # reaches a WebSocket handshake (no tenant resolver runs before the
        # upgrade), so it is the only organization the handshake can prove, and
        # never a query parameter — a socket can only ever subscribe to
        # channels of an organization the caller belongs to. Every
        # channel name embeds that id, which is what makes cross-organization
        # delivery impossible rather than merely unlikely.
        tenant_id = user.org_id or 0

        if not tenant_id:
            await ws.send_json(error_frame("No organization"))
            await ws.close(4002, "No organization")
            return

        params = parse_qs(ws.query_string)
        try:
            ticket_ids = _ids(params.get("ticket_id", []), "ticket_id")
            team_ids = _ids(params.get("team_id", []), "team_id")
        except ValueError as err:
            await ws.send_json(error_frame(str(err)))
            await ws.close(1008, "bad subscription")
            return
        if len(ticket_ids) + len(team_ids) > MAX_EXTRA_SUBSCRIPTIONS:
            await ws.send_json(
                error_frame(
                    f"at most {MAX_EXTRA_SUBSCRIPTIONS} ticket and "
                    "team subscriptions per socket"
                )
            )
            await ws.close(1008, "too many subscriptions")
            return

        async with ChannelBridge(max_queue=SOCKET_QUEUE) as bridge:
            bridge.subscribe(
                layer.channel(
                    notification_channel(
                        user_id, TenantRef(tenant_id, kind=TenantKind.ORGANIZATION)
                    )
                )
            )
            bridge.subscribe(layer.channel(dashboard_channel(tenant_id)))
            for tid in ticket_ids:
                bridge.subscribe(layer.channel(ticket_channel(tenant_id, tid)))
            for tid in team_ids:
                bridge.subscribe(layer.channel(team_channel(tenant_id, tid)))

            await ws.send_json(
                ws_frame(
                    "connected",
                    user_id=user_id,
                    tenant_id=tenant_id,
                    subscriptions=bridge.subscription_count(),
                )
            )

            async def subscribe_ticket(frame: dict[str, JSONValue]) -> None:
                tid = frame.get("ticket_id")
                if type(tid) is not int or tid <= 0:
                    await ws.send_json(
                        error_frame("ticket_id must be a positive integer")
                    )
                    return
                if bridge.subscription_count() >= MAX_EXTRA_SUBSCRIPTIONS + 2:
                    await ws.send_json(error_frame("Subscription limit reached"))
                    return
                name = ticket_channel(tenant_id, tid)
                bridge.subscribe(layer.channel(name))
                await ws.send_json(ws_frame("subscribed", ticket_id=tid))

            await ws_pump(
                ws,
                bridge,
                handlers={"subscribe_ticket": subscribe_ticket},
            )
