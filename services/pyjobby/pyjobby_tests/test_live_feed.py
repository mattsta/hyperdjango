"""
Comprehensive tests for live_feed.py - WebSocket Real-Time Monitoring.
Using LIVE database operations with NO MOCKS for maximum correctness guarantees!
"""

import asyncio
import inspect
import json
import re
import uuid
from datetime import UTC, datetime

import pytest
from hyperdjango.auth.user import SessionUser
from hyperdjango.jobs.access import VIEW
from hyperdjango.jobs.live_feed import (
    ACTIONS,
    DASHBOARD_HTML,
    LISTEN_CHANNELS,
    MAX_ERROR_MESSAGE_LENGTH,
    ClientConnection,
    LiveFeed,
)
from hyperdjango.listen import listener_stats, receivers_of
from hyperdjango.ratelimit import InMemoryRateLimitBackend
from hyperdjango.testkit import event_wait_ceiling
from hyperdjango.testkit.clock import HeldClock

from pyjobby_tests.conftest import unique_name
from pyjobby_tests.utils.front import FrontHarness, RecordingOutbox, Role
from pyjobby_tests.utils.listening import until_listening

#: A connection instant the tests hand a ClientConnection; nothing reads it
#: against a clock.
_CONNECTED = datetime(2009, 2, 13, 23, 31, 30, tzinfo=UTC)

#: A reader's account, for a client the test builds with no handshake: every
#: action asks whether the client's account may read (handle_message).
READER = SessionUser({"id": 1, "username": "reader", "permissions": [VIEW]})


class TestLiveFeedInit:
    """Test LiveFeed initialization."""

    async def test_init_defaults(self, database):
        """The server runs on the Database it is handed and starts with no
        clients, no subscriptions and no LISTEN."""
        server = LiveFeed(database)

        assert server.database is database
        assert server.max_subscriptions == 100
        assert server.max_actions_per_second == 10
        assert server.clients == {}
        assert server.subscriptions == {}
        for channel in LISTEN_CHANNELS:
            assert receivers_of(database.url, channel) == 0

    async def test_init_custom_params(self, database):
        """Test server initialization with custom parameters."""
        server = LiveFeed(database, max_subscriptions=50, max_actions_per_second=5)

        assert server.max_subscriptions == 50
        assert server.max_actions_per_second == 5

    async def test_init_stats(self, database):
        """Test that stats are properly initialized."""
        server = LiveFeed(database)

        assert server.stats["total_connections"] == 0
        assert server.stats["current_connections"] == 0
        assert server.stats["messages_sent"] == 0
        assert server.stats["messages_received"] == 0
        assert server.stats["events_received"] == 0
        assert server.stats["errors"] == 0


class TestClientConnection:
    """Test ClientConnection dataclass - covers lines 41-49."""

    def test_client_connection_creation(self):
        """Test creating a ClientConnection."""
        outbox = RecordingOutbox()
        conn = ClientConnection(
            outbox=outbox,
            channels={"jobs", "queues:default"},
            connected_at=_CONNECTED,
        )

        assert conn.outbox is outbox
        assert "jobs" in conn.channels
        assert "queues:default" in conn.channels
        assert conn.connected_at == _CONNECTED
        assert conn.actions_remaining is None
        assert conn.uid is None
        # No account: the operator actions are refused (see handle_message).
        assert conn.may_operate is False

    def test_client_connection_with_uid(self):
        """Test ClientConnection with uid for multi-tenancy."""
        conn = ClientConnection(
            outbox=RecordingOutbox(),
            channels=set(),
            connected_at=_CONNECTED,
            uid=12345,
        )

        assert conn.uid == 12345

    def test_connections_are_identities(self):
        """Two connections with the same fields are two clients: they are
        members of the subscription sets by identity."""
        a = ClientConnection(
            outbox=RecordingOutbox(), channels=set(), connected_at=_CONNECTED
        )
        b = ClientConnection(
            outbox=RecordingOutbox(), channels=set(), connected_at=_CONNECTED
        )
        assert a != b
        assert len({a, b}) == 2


class TestTheCallersDatabase:
    """Every query runs on the Database the caller handed the server."""

    async def test_queries_run_on_the_callers_database(self, database):
        """The server's reads answer through the caller's open Database."""
        server = LiveFeed(database)

        assert server.database is database
        assert await server.database.query_val("SELECT 1") == 1
        assert await server.get_live_worker_count() == 0

    async def test_listen_is_idempotent(self, database):
        """Calling listen() twice subscribes each channel once."""
        server = LiveFeed(database)
        try:
            await server.listen()
            await server.listen()
            for channel in LISTEN_CHANNELS:
                assert receivers_of(database.url, channel) == 1
        finally:
            server.unlisten()


class TestNotifyConnection:
    """LISTEN through the platform's hub (``hyperdjango.listen``)."""

    async def test_listen_subscribes_and_unlisten_ends_it(self, database):
        """listen() puts one receiver per channel on the hub; unlisten()
        takes every one of them off again (and is idempotent)."""
        server = LiveFeed(database)

        await server.listen()
        try:
            for channel in LISTEN_CHANNELS:
                assert receivers_of(database.url, channel) == 1
        finally:
            server.unlisten()
        server.unlisten()

        for channel in LISTEN_CHANNELS:
            assert receivers_of(database.url, channel) == 0

    async def test_a_notify_reaches_handle_notification(self, database):
        """A NOTIFY committed on a LISTENed channel is handed to the server
        on its own loop, with the channel and the payload."""
        server = LiveFeed(database)
        received: list[tuple[str, str]] = []
        arrived = asyncio.Event()

        payload = json.dumps({"id": 1, "probe": uuid.uuid4().hex})

        async def record(channel: str, delivered: str) -> None:
            received.append((channel, delivered))
            # Channels are database-wide: another file's NOTIFY may arrive
            # too, so only this test's payload ends the wait.
            if delivered == payload:
                arrived.set()

        server.process_notification = record

        await server.listen()
        try:
            await until_listening(database)
            await database.execute(
                "SELECT pg_notify($1, $2)", LISTEN_CHANNELS[0], payload
            )
            await asyncio.wait_for(arrived.wait(), timeout=event_wait_ceiling())
        finally:
            server.unlisten()

        assert (LISTEN_CHANNELS[0], payload) in received


class TestBroadcastChannels:
    """Test channel subscription and broadcasting - covers lines 162-175."""

    @pytest.mark.asyncio
    async def test_determine_broadcast_channel_job_done(self, database):
        """A jorb_done notification goes to the watchers of THAT job only.

        There is no per-transition channel to fan out any more: the whole
        system view is polled (see tests/test_ws_snapshot.py), and the only
        per-job push is the demand-gated completion of a watched job."""
        server = LiveFeed(database)

        data = {"id": 123, "state": "finished"}
        channel = server.determine_broadcast_channel("jorb_done", data)

        assert channel == "job:123"

    @pytest.mark.asyncio
    async def test_determine_broadcast_channel_schedule(self, database):
        """Test determining broadcast channel for schedule events."""
        server = LiveFeed(database)

        data = {"schedule_name": "daily-cleanup"}
        channel = server.determine_broadcast_channel("jorb_schedule_executed", data)

        assert channel == "schedules"


class TestMessageProcessing:
    """Test message processing - covers lines 129-159."""

    @pytest.mark.asyncio
    async def test_process_notification_json(self, database):
        """Test processing notification payload."""
        server = LiveFeed(database)

        # Process a job completion notification
        payload = json.dumps(
            {"install": server.install, "id": 123, "state": "finished"}
        )

        # This should not raise
        await server.process_notification("jorb_done", payload)

        # Stats should be updated
        assert server.stats["events_received"] == 1


class TestQueueStatsQuery:
    """Test queue stats query - covers lines 545-578."""

    @pytest.mark.asyncio
    async def test_get_queue_stats(self, database, db_pool):
        """Test getting queue statistics for broadcasts."""
        server = LiveFeed(database)

        # Create some jobs
        conn = db_pool
        queue = unique_name("ws_stats")
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('StatsJob', '{}', $1, 100, 'queued')
        """,
            queue,
        )
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('StatsJob', '{}', $1, 100, 'running')
        """,
            queue,
        )

        # Query stats through the server's Database
        conn = server.database
        rows = await conn.query("""
            SELECT queue, state, COUNT(*) as count
            FROM jorb
            WHERE state IN ('queued', 'running', 'waiting')
            GROUP BY queue, state
        """)

        assert len(rows) > 0


class TestOnTheFront:
    """The feed's surfaces on the service front: the dashboard page, /ws and
    the counters' route.

    Every test here drives the front conftest builds -- the SAME routes
    ``install_front`` puts on the service's app -- rather than re-declaring a
    handler in the test. A test that rebuilds the handler it is checking
    passes whatever the front does, including nothing.
    """

    @pytest.mark.asyncio
    async def test_the_counters_route(self, front: FrontHarness, database):
        """notify_connection is the hub's reading: False until the feed
        LISTENs and True once the hub has its channels on the wire."""
        client = await front.client(Role.VIEWER)

        resp = client.get("/api/live")
        assert resp.status == 200
        assert resp.json()["notify_connection"] is False

        await front.feed.listen()
        try:
            await until_listening(database)

            data = client.get("/api/live").json()
            assert data["status"] == "healthy"
            assert "stats" in data
            assert data["notify_connection"] is True
        finally:
            front.feed.unlisten()

    @pytest.mark.asyncio
    async def test_the_websocket_accepts_a_signed_in_viewer(self, front: FrontHarness):
        socket = await front.connect(await front.client(Role.VIEWER))
        welcome = await socket.receive()
        assert welcome is not None
        assert welcome["type"] == "connected"
        assert welcome["data"]["server"] == "jobs-websocket"
        assert len(front.feed.clients) == 1
        await socket.close()
        assert front.feed.clients == {}

    @pytest.mark.asyncio
    async def test_the_dashboard_is_served_at_live(self, front: FrontHarness):
        """The page ships in the wheel and is served from it, behind the
        sign-in like every page."""
        resp = (await front.client(Role.VIEWER)).get("/live")
        assert resp.status == 200
        assert resp.headers["content-type"].startswith("text/html")

        body = resp.text()
        assert "<title>Jobs Live Dashboard</title>" in body
        assert "Real-time job monitoring and management" in body

    @pytest.mark.asyncio
    async def test_the_dashboard_derives_its_websocket_url(self, front: FrontHarness):
        """The served page must reach the websocket it was served BY.

        The URL is derived from the page's own origin, so the dashboard works
        on any host and port and behind a TLS proxy (wss:// follows
        https://). No literal URL survives: a page opened as a file:// has no
        session for the feed to admit, so it has no fallback to point at.
        """
        body = (await front.client(Role.VIEWER)).get("/live").text()

        assert (
            "(location.protocol === 'https:' ? 'wss://' : 'ws://') "
            "+ location.host + '/ws'" in body
        )
        assert "ws://localhost" not in body

    def test_dashboard_only_sends_actions_the_server_accepts(self):
        """Every frame `type:` the page sends is a verb the dispatcher answers.

        This is the drift that shipped once already: the server's `retry_job`
        was renamed to `rerun_job` and the page kept sending the dead name, so
        the button did nothing but log an error into a panel nobody reads.
        Both sides are checked against ACTIONS -- the table `handle_message`
        itself dispatches on -- so neither can be renamed alone.
        """
        html = DASHBOARD_HTML.read_text(encoding="utf-8")
        sent = set(re.findall(r"type:\s*'([a-z_]+)'", html))

        assert sent, "no `type:` strings found in the dashboard -- bad regex?"
        assert sent <= set(ACTIONS), (
            f"the dashboard sends actions the server does not accept: "
            f"{sorted(sent - set(ACTIONS))}"
        )

    def test_every_dispatched_action_names_a_real_handler(self):
        """ACTIONS holds METHOD NAMES, resolved at dispatch time, so a typo
        or a renamed handler would surface as an internal error on a live
        socket instead of here."""
        for action, handler_name in ACTIONS.items():
            handler = vars(LiveFeed).get(handler_name)
            assert handler is not None, f"{action} -> missing {handler_name}()"
            assert inspect.iscoroutinefunction(handler), (
                f"{action} -> {handler_name}() is not awaitable"
            )


class TestHandleNotification:
    """Test handle_notification callback - covers line 127."""

    @pytest.mark.asyncio
    async def test_handle_notification_schedules_task(self, database):
        """Test that handle_notification schedules an async task."""
        server = LiveFeed(database)

        # Track if process_notification was called
        called = []
        original_process = server.process_notification

        async def mock_process(channel, payload):
            called.append((channel, payload))
            return await original_process(channel, payload)

        server.process_notification = mock_process

        # Call handle_notification
        payload = json.dumps({"install": server.install, "id": 1, "state": "finished"})
        server.handle_notification("jorb_done", payload)

        # The scheduled task, awaited: it is the one the feed is holding.
        await asyncio.gather(*server._notification_tasks)

        assert len(called) == 1
        assert called[0][0] == "jorb_done"


class TestProcessNotificationErrors:
    """Test process_notification error handling - covers lines 154-159."""

    @pytest.mark.asyncio
    async def test_process_notification_invalid_json(self, database):
        """Test handling of invalid JSON payload."""
        server = LiveFeed(database)

        # Process invalid JSON
        await server.process_notification("jorb_done", "not valid json")

        # Error should be recorded in stats
        assert server.stats["errors"] == 1

    @pytest.mark.asyncio
    async def test_process_notification_json_decode_error(self, database):
        """Test JSON decode error handling."""
        server = LiveFeed(database)

        # Process malformed JSON
        await server.process_notification("test", "{invalid}")

        assert server.stats["errors"] == 1
        assert server.stats["events_received"] == 0


class TestDetermineChannelFallback:
    """Every routed event type, and what an unrouted one falls back to."""

    async def test_unknown_event_type(self, database):
        """Test unknown event type defaults to 'jobs' channel."""
        server = LiveFeed(database)

        data = {"something": "else"}
        channel = server.determine_broadcast_channel("unknown_event", data)

        assert channel == "jobs"


class TestBroadcastEventNoClients:
    """Test broadcast_event when no clients are subscribed - covers lines 507-528."""

    @pytest.mark.asyncio
    async def test_broadcast_to_empty_channel(self, database):
        """Test broadcasting to channel with no subscribers."""
        server = LiveFeed(database)

        # No clients subscribed
        event = {"type": "test", "data": {}}

        # Should not raise
        server.broadcast_event("empty_channel", event)

        # Messages sent should still be 0
        assert server.stats["messages_sent"] == 0

    @pytest.mark.asyncio
    async def test_a_subscriber_leaving_mid_fanout_does_not_drop_the_rest(
        self, database
    ):
        """The subscriber set can change under the fan-out -- a client
        disconnecting on another socket's thread is the ordinary way.

        Iterating the live set raised RuntimeError partway through, which
        abandoned the broadcast: every subscriber after the mutation lost an
        event the ones before it received, and a job watch has no polling
        fallback to learn it another way. The fan-out iterates a snapshot.
        """
        server = LiveFeed(database)
        channel = "jobs"
        delivered: list[str] = []

        class LeavingOutbox:
            def __init__(self, name: str) -> None:
                self.name = name
                self.client: ClientConnection | None = None

            def put(self, event: dict) -> None:
                delivered.append(self.name)
                # the client hangs up as soon as it has the event, which is
                # `detach` removing it from the live subscriber set -- and
                # whichever client the set happens to yield first, the
                # removal lands before the fan-out has finished with it
                assert self.client is not None
                server.detach(self.client, channel)

        for name in ("a", "b", "c"):
            outbox = LeavingOutbox(name)
            outbox.client = ClientConnection(
                outbox=outbox, channels=set(), connected_at=_CONNECTED
            )
            server.attach(outbox.client, channel)

        server.broadcast_event(channel, {"type": "probe", "data": {}})

        assert sorted(delivered) == ["a", "b", "c"], (
            f"the fan-out stopped when a subscriber left mid-broadcast: only "
            f"{sorted(delivered)} were delivered"
        )
        assert channel not in server.subscriptions


class TestSendError:
    """send_error: one bounded error event, queued for the client."""

    @pytest.mark.asyncio
    async def test_send_error_queues_a_bounded_error(self, database):
        server = LiveFeed(database)
        outbox = RecordingOutbox()
        client = ClientConnection(
            outbox=outbox, channels=set(), connected_at=_CONNECTED
        )

        server.send_error(client, "x" * 10_000)

        (event,) = outbox.sent
        assert event["type"] == "error"
        assert len(event["detail"]) == MAX_ERROR_MESSAGE_LENGTH
        assert server.stats["messages_sent"] == 1


class TestHandleGetStats:
    """Test handle_get_stats method."""

    @pytest.mark.asyncio
    async def test_stats_handler_exists(self, database):
        """Test that stats handler is available."""
        server = LiveFeed(database)

        assert inspect.iscoroutinefunction(server.handle_get_stats)


GET_STATS_FRAME = json.dumps({"type": "get_stats"})


def _held_feed(database, **kwargs: int) -> tuple[LiveFeed, HeldClock]:
    """A feed whose action limiter reads a held clock (100.0: the start of a
    one-second window), so a burst is one instant however long its actions
    take on a loaded host."""
    clock = HeldClock()
    feed = LiveFeed(database, limiter=InMemoryRateLimitBackend(clock=clock), **kwargs)
    return feed, clock


class TestRateLimiting:
    """Per-client action limit, on the platform's in-process limiter.

    Metering lives in handle_text_frame, ahead of json.loads and the action
    lookup, so these drive raw frames rather than decoded messages. The
    limiter's clock is held: each action here runs a real stats query, and on
    a loaded host ten of them took longer than the one-second window; the
    clock moves only when the test moves it.
    """

    @pytest.mark.asyncio
    async def test_burst_over_limit_rejected(self, database):
        """More than max_actions_per_second in one burst gets rejected."""
        server, _ = _held_feed(database)
        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )

        for _ in range(server.max_actions_per_second):
            await server.handle_text_frame(client, GET_STATS_FRAME)

        assert all(e["type"] == "stats" for e in ws.sent)

        # 11th action within the same second must be rejected
        await server.handle_text_frame(client, GET_STATS_FRAME)
        assert ws.sent[-1]["type"] == "error"
        assert "Rate limit" in ws.sent[-1]["detail"]

    @pytest.mark.asyncio
    async def test_a_spent_window_still_refuses_later_in_it(self, database):
        """A window spent at its start still refuses half a second on."""
        server, clock = _held_feed(database)
        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        for _ in range(server.max_actions_per_second):
            assert not server.is_rate_limited(client)

        clock.advance(0.5)
        await server.handle_text_frame(client, GET_STATS_FRAME)
        assert ws.sent[-1]["type"] == "error"
        assert "Rate limit" in ws.sent[-1]["detail"]

    @pytest.mark.asyncio
    async def test_the_next_window_admits_again(self, database):
        """Actions in a window that has passed no longer count."""
        server, clock = _held_feed(database)
        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        for _ in range(server.max_actions_per_second):
            assert not server.is_rate_limited(client)
        assert server.is_rate_limited(client)

        clock.advance(1.5)
        await server.handle_text_frame(client, GET_STATS_FRAME)
        assert ws.sent[-1]["type"] == "stats"
        # One action of the new window spent, by this stats request.
        remaining = ws.sent[-1]["data"]["client"]["actions_remaining"]
        assert remaining == server.max_actions_per_second - 1

    @pytest.mark.asyncio
    async def test_unparseable_frame_costs_a_token(self, database):
        """A frame that never parses is metered all the same."""
        server, _ = _held_feed(database, max_actions_per_second=1)
        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )

        await server.handle_text_frame(client, "{not json")
        assert ws.sent[-1]["detail"] == "Invalid JSON"
        assert client.actions_remaining == 0

        await server.handle_text_frame(client, GET_STATS_FRAME)
        assert ws.sent[-1]["detail"] == "Rate limit exceeded"

    def test_connections_are_counted_apart(self, database):
        """One connection spending its window leaves another's alone."""
        server, _ = _held_feed(database, max_actions_per_second=1)
        first = ClientConnection(
            outbox=RecordingOutbox(), channels=set(), connected_at=_CONNECTED
        )
        second = ClientConnection(
            outbox=RecordingOutbox(), channels=set(), connected_at=_CONNECTED
        )
        assert not server.is_rate_limited(first)
        assert server.is_rate_limited(first)
        assert not server.is_rate_limited(second)

    def test_two_feeds_count_apart(self, database):
        """Two feeds sharing the process limiter do not share a count."""
        limiter = InMemoryRateLimitBackend(clock=HeldClock())
        one = LiveFeed(database, limiter=limiter, max_actions_per_second=1)
        two = LiveFeed(database, limiter=limiter, max_actions_per_second=1)
        client = ClientConnection(
            outbox=RecordingOutbox(), channels=set(), connected_at=_CONNECTED
        )
        assert not one.is_rate_limited(client)
        assert one.is_rate_limited(client)
        assert not two.is_rate_limited(client)

    def test_disconnect_releases_the_count(self, database):
        """A disconnected client's bucket is released, not left to the cap."""
        server, _ = _held_feed(database, max_actions_per_second=1)
        client = server.connect(RecordingOutbox(), user=READER)
        assert not server.is_rate_limited(client)
        assert server.is_rate_limited(client)
        server.disconnect(client)
        assert not server.is_rate_limited(client), "a fresh bucket after release"


class TestNotificationTaskTracking:
    """Test that fire-and-forget notification tasks are tracked and bounded."""

    @pytest.mark.asyncio
    async def test_task_tracked_then_discarded(self, database):
        """Tasks are held in the set while running, discarded when done."""
        server = LiveFeed(database)

        payload = json.dumps({"install": server.install, "id": 1, "state": "finished"})
        server.handle_notification("jorb_done", payload)

        assert len(server._notification_tasks) == 1

        await asyncio.gather(*server._notification_tasks)

        assert len(server._notification_tasks) == 0
        assert server.stats["events_received"] == 1

    @pytest.mark.asyncio
    async def test_notification_dropped_when_over_cap(self, database):
        """Notifications are dropped when too many tasks are pending."""
        server = LiveFeed(database)

        # Simulate a full backlog of pending tasks
        server._notification_tasks = {
            object() for _ in range(server.max_pending_notifications)
        }

        payload = json.dumps({"install": server.install, "id": 1, "state": "finished"})
        server.handle_notification("jorb_done", payload)

        # Nothing added -- so nothing will be processed: the notification
        # never became a task.
        assert len(server._notification_tasks) == server.max_pending_notifications
        assert server.stats["events_received"] == 0


class TestJobActionHandlers:
    """cancel/retry handlers use the shared v1 db primitives and shapes."""

    @pytest.mark.asyncio
    async def test_cancel_queued_job(self, database, db_pool):
        """Cancelling a queued job cancels it immediately."""
        server = LiveFeed(database)
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('WsCancelJob', '{}', 'test', 100, 'queued')
            RETURNING id
        """)

        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        await server.handle_cancel_job(client, {"job_id": job_id})

        assert ws.sent[-1]["type"] == "job_cancelled"
        assert ws.sent[-1]["data"] == {
            "job_id": job_id,
            "state": "cancelled",
            "cancel_requested": False,
        }

        state = await conn.query_val("SELECT state FROM jorb WHERE id = $1", job_id)
        assert state == "cancelled"

    @pytest.mark.asyncio
    async def test_cancel_running_job_requests_cancel(self, database, db_pool):
        """Cancelling a running job delivers a cancel request instead."""
        server = LiveFeed(database)
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('WsCancelRun', '{}', 'test', 100, 'running')
            RETURNING id
        """)

        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        await server.handle_cancel_job(client, {"job_id": job_id})

        assert ws.sent[-1]["type"] == "job_cancelled"
        assert ws.sent[-1]["data"] == {
            "job_id": job_id,
            "state": "running",
            "cancel_requested": True,
        }

        row = await conn.query_one(
            "SELECT state, cancel_requested FROM jorb WHERE id = $1", job_id
        )
        assert row["state"] == "running"
        assert row["cancel_requested"] is True

    @pytest.mark.asyncio
    async def test_retry_crashed_job_same_row(self, database, db_pool):
        """Retry requeues the SAME row; the reply is the rerun's outcome."""
        server = LiveFeed(database)
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state,
                              error_count)
            VALUES ('WsRetryJob', '{}', 'test', 100, 'dead_lettered', 5)
            RETURNING id
        """)

        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        await server.handle_rerun_job(client, {"job_id": job_id})

        assert ws.sent[-1]["type"] == "job_rerun"
        assert ws.sent[-1]["data"] == {
            "job_id": job_id,
            "state": "queued",
            "fresh": True,
        }

        row = await conn.query_one(
            "SELECT state, error_count FROM jorb WHERE id = $1", job_id
        )
        assert row["state"] == "queued"
        assert row["error_count"] == 0

    @pytest.mark.asyncio
    async def test_retry_running_job_rejected(self, database, db_pool):
        """A running job cannot be rerun."""
        server = LiveFeed(database)
        conn = db_pool
        job_id = await conn.query_val("""
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('WsRetryRun', '{}', 'test', 100, 'running')
            RETURNING id
        """)

        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        await server.handle_rerun_job(client, {"job_id": job_id})

        assert ws.sent[-1]["type"] == "error"


class TestStatsControlPlane:
    """get_stats / periodic broadcast include paused flags + live workers."""

    @pytest.mark.asyncio
    async def test_get_stats_includes_paused_and_workers(self, database, db_pool):
        """stats reply carries jorb_queue paused flags and live worker count."""
        server = LiveFeed(database)
        queue = unique_name("ws_ctrl")
        conn = db_pool
        await conn.execute(
            "INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)",
            queue,
        )
        await conn.execute("""
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('ws_host', 4321, 'default')
        """)

        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )
        await server.handle_get_stats(client, {})

        data = ws.sent[-1]["data"]
        assert ws.sent[-1]["type"] == "stats"
        assert data["queues"][queue]["paused"] is True
        assert data["workers_live"] == 1

    @pytest.mark.asyncio
    async def test_get_stats_on_an_empty_database_defaults(self, database):
        """With no queue controls and no workers, stats still answer, with
        the empty defaults."""
        server = LiveFeed(database)
        ws = RecordingOutbox()
        client = ClientConnection(
            outbox=ws, channels=set(), connected_at=_CONNECTED, user=READER
        )

        await server.handle_get_stats(client, {})

        data = ws.sent[-1]["data"]
        assert data["queues"] == {}
        assert data["workers_live"] == 0

    @pytest.mark.asyncio
    async def test_collect_snapshot(self, database, db_pool):
        """Broadcast stats carry depths, paused flag, and worker count."""
        server = LiveFeed(database)
        busy_queue = unique_name("ws_busy")
        idle_paused = unique_name("ws_idle")
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb (job_name, kwargs, queue, priority, state)
            VALUES ('WsStatsJob', '{}', $1, 100, 'queued'),
                   ('WsStatsJob', '{}', $1, 100, 'running')
        """,
            busy_queue,
        )
        # Paused queue with no pending jobs must still be reported
        await conn.execute(
            "INSERT INTO jorb_queue (name, paused) VALUES ($1, TRUE)",
            idle_paused,
        )
        await conn.execute("""
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('ws_host', 8765, 'default')
        """)

        stats = (await server.collect_snapshot())["queues"]

        busy = stats[busy_queue]
        assert busy["queued"] == 1
        assert busy["running"] == 1
        assert busy["paused"] is False
        assert busy["workers_live"] == 1

        idle = stats[idle_paused]
        assert idle["queued"] == 0
        assert idle["paused"] is True


class TestNotifyConnectionListen:
    """The channels listen() puts on the wire."""

    @pytest.mark.asyncio
    async def test_listen_channels_configured(self, database):
        """Every channel in LISTEN_CHANNELS is LISTENed on the hub's
        connection, and nothing it does not want."""
        server = LiveFeed(database)

        await server.listen()
        try:
            await until_listening(database)
            stats = listener_stats(database.url)
            assert stats is not None
            assert stats.connected
            assert stats.wanted == len(LISTEN_CHANNELS)
            assert stats.on_wire == len(LISTEN_CHANNELS)
            assert stats.missing == 0
        finally:
            server.unlisten()
