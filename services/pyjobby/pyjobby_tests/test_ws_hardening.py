"""Hostile-input, rate-limit and authorization-boundary tests for the live
dashboard feed.

``tests/test_live_feed.py`` drives most handlers directly, with a recording
outbox. Everything here goes over a socket to the front's ``/ws`` -- the
platform's WebSocket dispatch and pre-upgrade guard, on the app's ASGI
interface (``FrontHarness.connect``) -- with a real PostgreSQL pool, because
the properties under test (frames the feed must survive, the per-connection
rate limiter, per-connection bookkeeping, LISTEN/NOTIFY fan-out, who may
connect and who may act) only exist end to end.

Contents:

1. Rate limiter under adversarial traffic shapes.
2. Malformed / hostile frames: the feed must answer and stay alive.
3. Subscription limits, idempotency, and post-disconnect bookkeeping.
4. ``TestMutationBoundary`` — the executable specification of what a
   signed-in client can do to the database, and that a viewer cannot.
5. Notification task bounding.
6. Who may connect: the upgrade is decided before the handshake.
7. An open socket's account is asked again: an ended session or a revoked
   key acts no more, and a reader whose session ended is disconnected; the
   connection cap holds under concurrent handshakes.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from hyperdjango.auth.permissions import end_user_sessions
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.db import ProgrammingError
from hyperdjango.jobs import live_feed
from hyperdjango.jobs.access import OPERATE
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.keys import front_key_auth
from hyperdjango.jobs.live_feed import (
    ACTIONS,
    INTERNAL_ERROR_MESSAGE,
    MAX_CHANNEL_NAME_LENGTH,
    MAX_CLIENTS,
    MAX_ERROR_MESSAGE_LENGTH,
    MAX_MESSAGE_LENGTH,
    ClientConnection,
    LiveFeed,
)
from hyperdjango.jobs.procs import wait_until
from hyperdjango.ratelimit import InMemoryRateLimitBackend
from hyperdjango.testkit.clock import HeldClock
from hyperdjango.websocket import UpgradeAdmission

from pyjobby_tests.utils.front import (
    FrontHarness,
    FrontSocket,
    Role,
    SocketRefused,
)
from pyjobby_tests.utils.logs import captured_log

# =============================================================================
# Harness
# =============================================================================


@dataclass
class WsHarness:
    """A front serving one LiveFeed, and the sockets opened to it."""

    front: FrontHarness
    server: LiveFeed
    #: The clock the feed's action limiter reads: held, so a burst is one
    #: instant however long its round trips take, and the next window is
    #: reached by advancing it.
    clock: HeldClock
    role: Role = Role.OPERATOR

    async def connect(self, role: Role | None = None) -> FrontSocket:
        """Open /ws as a fresh signed-in account (an operator unless
        ``role`` says otherwise) and consume the welcome frame."""
        client = await self.front.client(self.role if role is None else role)
        ws = await self.front.connect(client)
        hello = await recv(ws)
        assert hello["type"] == "connected"
        assert hello["data"]["server"] == "jobs-websocket"
        return ws

    def server_side(self, index: int = 0) -> ClientConnection:
        """The feed's own record of the nth accepted client."""
        return list(self.server.clients.values())[index]


async def recv(ws: FrontSocket, timeout: float = 5.0) -> dict:
    """Receive one JSON frame (fails on close or timeout)."""
    frame = await ws.receive(timeout)
    assert frame is not None, f"the socket closed ({ws.close_code})"
    return frame


async def ask(ws: FrontSocket, payload: Any) -> dict:
    """Send a frame (dict -> JSON, str -> verbatim) and read the reply."""
    if isinstance(payload, str):
        await ws.send_str(payload)
    else:
        await ws.send_json(payload)
    return await recv(ws)


@pytest_asyncio.fixture
async def ws_factory(database: Database, front: FrontHarness):
    """Factory for fronts serving a fresh LiveFeed.

    Each call builds a LiveFeed (so ``stats`` counters start at zero) with
    the limits it is given, on the test's real Database, serves it on a
    front, and returns a harness. Sockets close and LISTENs end at teardown.
    """
    feeds: list[LiveFeed] = []

    async def _make(**kwargs: Any) -> WsHarness:
        clock = HeldClock()
        server = LiveFeed(
            database, limiter=InMemoryRateLimitBackend(clock=clock), **kwargs
        )
        feeds.append(server)
        return WsHarness(front=front.with_feed(server), server=server, clock=clock)

    yield _make

    await front.close_sockets()
    for server in feeds:
        server.unlisten()


async def make_job(
    pool: Database,
    queue: str,
    state: str = "queued",
    *,
    job_name: str = "HardeningJob",
    uid: int | None = None,
    error_count: int = 0,
) -> int:
    """Insert one job row directly and return its id."""
    conn = pool
    job_id: int = await conn.query_val(
        """
        INSERT INTO jorb (job_name, kwargs, queue, priority, state, uid,
                          error_count)
        VALUES ($1, '{}', $2, 100, $3::text, $4, $5)
        RETURNING id
        """,
        job_name,
        queue,
        state,
        uid,
        error_count,
    )
    return job_id


async def job_row(pool: Database, job_id: int) -> dict[str, Any]:
    conn = pool
    row = await conn.query_one("SELECT * FROM jorb WHERE id = $1", job_id)
    assert row is not None
    return row


# =============================================================================
# 1. Rate limiting under adversarial traffic shapes
# =============================================================================

# 'subscribe' with an empty channel list is the cheapest rate-limited action:
# it touches no database, so burst timing measures the limiter, not PostgreSQL.
PING = frozendict({"type": "subscribe", "channels": []})


class TestRateLimiterUnderAdversarialTraffic:
    """The limiter is the platform's in-process limiter, one key per
    connection: ``max_actions_per_second`` per one-second window. These tests
    drive real frames, not the handler directly, with the limiter's clock held
    (``WsHarness.clock``) so time passes only when the test says so."""

    @pytest.mark.asyncio
    async def test_straight_burst_over_limit_is_rejected(self, ws_factory):
        """The first N actions in a second are served; the N+1th is refused
        and the connection survives."""
        h = await ws_factory(max_actions_per_second=5)
        ws = await h.connect()

        for i in range(5):
            reply = await ask(ws, PING)
            assert reply["type"] == "subscribed", f"action {i} was refused"

        refused = await ask(ws, PING)
        assert refused["type"] == "error"
        assert refused["detail"] == "Rate limit exceeded"

        # Still refused while the window is full, and still connected.
        again = await ask(ws, PING)
        assert again["detail"] == "Rate limit exceeded"
        assert not ws.closed
        assert h.server.stats["current_connections"] == 1

    @pytest.mark.asyncio
    async def test_burst_pause_burst_refills_but_stays_bounded(self, ws_factory):
        """burst -> 1.1 s on the limiter's clock -> burst.

        This is the shape a counter gets wrong in one direction or the other:
        either the second burst is wrongly refused (the count never decays)
        or the limit never comes back. The second burst is served in full and
        the overflow refused again.
        """
        h = await ws_factory(max_actions_per_second=5)
        ws = await h.connect()

        for _ in range(5):
            assert (await ask(ws, PING))["type"] == "subscribed"
        assert (await ask(ws, PING))["detail"] == "Rate limit exceeded"

        h.clock.advance(1.1)

        for i in range(5):
            reply = await ask(ws, PING)
            assert reply["type"] == "subscribed", (
                f"action {i} of the post-pause burst was wrongly refused: {reply}"
            )
        assert (await ask(ws, PING))["detail"] == "Rate limit exceeded"

        # The window admits exactly the limit, never more.
        assert h.server_side().actions_remaining == 0

    @pytest.mark.asyncio
    async def test_sustained_just_under_limit_is_never_rejected(self, ws_factory):
        """4 actions/second against a limit of 5, sustained for 3 seconds of
        the limiter's clock: not one refusal."""
        h = await ws_factory(max_actions_per_second=5)
        ws = await h.connect()

        for i in range(12):
            reply = await ask(ws, PING)
            assert reply["type"] == "subscribed", f"message {i} refused: {reply}"
            h.clock.advance(0.25)

        assert h.server.stats["messages_received"] == 12

    @pytest.mark.asyncio
    async def test_rate_limit_is_per_connection_not_global(self, ws_factory):
        """One abusive client cannot exhaust another client's budget."""
        h = await ws_factory(max_actions_per_second=3)
        abusive = await h.connect()
        victim = await h.connect()

        for _ in range(3):
            assert (await ask(abusive, PING))["type"] == "subscribed"
        assert (await ask(abusive, PING))["detail"] == "Rate limit exceeded"

        for _ in range(3):
            assert (await ask(victim, PING))["type"] == "subscribed"

    @pytest.mark.asyncio
    async def test_unparseable_frames_are_metered_before_parsing(self, ws_factory):
        """Every inbound frame is metered *before* json.loads and before the
        action lookup, so the cheapest frames to send are limited exactly like
        valid requests. With a limit of 1, the first invalid frame is answered
        and every subsequent one is refused."""
        h = await ws_factory(max_actions_per_second=1)
        ws = await h.connect()

        assert (await ask(ws, "{not json"))["detail"] == "Invalid JSON"

        for _ in range(19):
            reply = await ask(ws, "{not json")
            assert reply["detail"] == "Rate limit exceeded"

        client = h.server_side()
        assert client.actions_remaining == 0
        # The budget really is spent: a valid action is refused as well.
        assert (await ask(ws, PING))["detail"] == "Rate limit exceeded"

    @pytest.mark.asyncio
    async def test_unknown_action_flood_is_metered(self, ws_factory):
        """The other unmetered path: a frame that parses but names no known
        action still costs a token."""
        h = await ws_factory(max_actions_per_second=2)
        ws = await h.connect()

        for _ in range(2):
            reply = await ask(ws, {"type": "nope"})
            assert reply["detail"] == "Unknown frame type: nope"

        assert (await ask(ws, {"type": "nope"}))["detail"] == ("Rate limit exceeded")

    @pytest.mark.asyncio
    async def test_oversized_frames_are_metered(self, ws_factory):
        """So is a frame that is refused for its size.

        The native server refuses a frame over its own WS_MAX_MESSAGE_SIZE at
        the framing layer; under it, the character bound is the one a frame
        meets, and it is metered like every other refusal. The string is
        handed to handle_text_frame directly, which is exactly what the
        guard is retained for.
        """
        h = await ws_factory(max_actions_per_second=2)
        ws = await h.connect()
        client = h.server_side()
        blob = "x" * (MAX_MESSAGE_LENGTH + 1)

        for _ in range(2):
            await h.server.handle_text_frame(client, blob)
            assert (await recv(ws))["detail"].startswith("Message too large")

        await h.server.handle_text_frame(client, blob)
        assert (await recv(ws))["detail"] == "Rate limit exceeded"


# =============================================================================
# 2. Malformed and hostile frames
# =============================================================================

JOB_ID_RANGE_ERROR = "job_id must be between 0 and 9223372036854775807"
PRIORITY_RANGE_ERROR = "priority must be between -2147483648 and 2147483647"


def priority_ceiling_error(value: int, ceiling: int = DEFAULT_PRIORITY_CEILING) -> str:
    """The reply for a priority no worker at `ceiling` could ever claim.

    Spelled out here rather than imported so the wording is pinned by a test:
    it is the only thing that tells an operator the ordering is inverted, and
    the inverted ordering is what produces the bad value.
    """
    return (
        f"priority {value} is above the worker priority ceiling "
        f"({ceiling}): the job would sit 'queued' forever, unclaimable. "
        f"LOWER is MORE urgent, so least-urgent work wants a value just "
        f"under {ceiling}."
    )


# (frame, exact reply message). Every malformed frame now has a deterministic
# reply: validation happens in the dispatcher, so no hostile value reaches
# the driver and no reply carries a driver/PostgreSQL message.
EXACT_FRAME_CASES: tuple[tuple[Any, str], ...] = (
    ("not json at all", "Invalid JSON"),
    ("{not json", "Invalid JSON"),
    ("", "Invalid JSON"),
    # Valid JSON, but not a message. Refused by shape, and told so: these
    # used to answer with the AttributeError from `data.get(...)`, which
    # named a Python type and an attribute to a client that asked a
    # well-formed question badly.
    ('"a bare string"', "Message must be a JSON object"),
    ("123", "Message must be a JSON object"),
    ("null", "Message must be a JSON object"),
    ("[]", "Message must be a JSON object"),
    ("[1, 2, 3]", "Message must be a JSON object"),
    ("true", "Message must be a JSON object"),
    ({"no_action_here": 1}, "Missing 'type' field"),
    ({"type": None}, "Missing 'type' field"),
    ({"type": ""}, "Missing 'type' field"),
    ({"type": 0}, "Missing 'type' field"),
    ({"type": "nope"}, "Unknown frame type: nope"),
    ({"type": "ENQUEUE"}, "Unknown frame type: ENQUEUE"),
    ({"type": ["subscribe"]}, "Unknown frame type: ['subscribe']"),
    ({"type": "cancel_job"}, "Missing job_id"),
    ({"type": "cancel_job", "job_id": None}, "Missing job_id"),
    # job_id 0 is well-formed (just not a real id): an explicit None check
    # distinguishes "absent" from "falsy".
    ({"type": "cancel_job", "job_id": 0}, "Job 0 not found"),
    ({"type": "cancel_job", "job_id": False}, "job_id must be an integer"),
    ({"type": "cancel_job", "job_id": "abc"}, "job_id must be an integer"),
    ({"type": "cancel_job", "job_id": "1"}, "job_id must be an integer"),
    ({"type": "cancel_job", "job_id": 1.5}, "job_id must be an integer"),
    ({"type": "cancel_job", "job_id": [1, 2]}, "job_id must be an integer"),
    ({"type": "cancel_job", "job_id": {"a": 1}}, "job_id must be an integer"),
    ({"type": "cancel_job", "job_id": -1}, JOB_ID_RANGE_ERROR),
    ({"type": "cancel_job", "job_id": 2**63}, JOB_ID_RANGE_ERROR),
    ({"type": "rerun_job"}, "Missing job_id"),
    ({"type": "rerun_job", "job_id": 0}, "Job 0 not found"),
    ({"type": "rerun_job", "job_id": "abc"}, "job_id must be an integer"),
    ({"type": "rerun_job", "job_id": 2**63}, JOB_ID_RANGE_ERROR),
    ({"type": "set_priority"}, "Missing job_id"),
    ({"type": "set_priority", "job_id": 1}, "Missing priority"),
    ({"type": "set_priority", "priority": 1}, "Missing job_id"),
    (
        {"type": "set_priority", "job_id": 1, "priority": "high"},
        "priority must be an integer",
    ),
    (
        {"type": "set_priority", "job_id": 1, "priority": True},
        "priority must be an integer",
    ),
    (
        {"type": "set_priority", "job_id": 1, "priority": 2**40},
        PRIORITY_RANGE_ERROR,
    ),
    # The int32 column is not the real bound: the worker ceiling is, and it
    # is checked before the job is even looked up.
    (
        {
            "type": "set_priority",
            "job_id": 1,
            "priority": DEFAULT_PRIORITY_CEILING + 1,
        },
        priority_ceiling_error(DEFAULT_PRIORITY_CEILING + 1),
    ),
    ({"type": "subscribe", "channels": "notalist"}, "channels must be an array"),
    ({"type": "subscribe", "channels": 7}, "channels must be an array"),
    ({"type": "unsubscribe", "channels": 7}, "channels must be an array"),
    ({"type": "subscribe", "channels": [1]}, "channel names must be strings"),
    ({"type": "unsubscribe", "channels": [None]}, "channel names must be strings"),
)


class TestHostileFrames:
    """Every malformed frame gets an error reply; the connection survives all
    of them and other clients are untouched."""

    @pytest.mark.asyncio
    async def test_every_malformed_frame_gets_the_documented_error(self, ws_factory):
        h = await ws_factory(max_actions_per_second=10_000)
        ws = await h.connect()

        for frame, expected in EXACT_FRAME_CASES:
            reply = await ask(ws, frame)
            assert reply["type"] == "error", (frame, reply)
            assert reply["detail"] == expected, frame

        # After every hostile frame the socket is still fully usable.
        assert not ws.closed
        assert (await ask(ws, {"type": "get_stats"}))["type"] == "stats"

    @pytest.mark.asyncio
    async def test_hostile_frames_do_not_disturb_other_clients(self, ws_factory):
        """A second connection keeps working, keeps its subscriptions, and
        still receives broadcasts while the first is abused."""
        h = await ws_factory(max_actions_per_second=10_000)
        attacker = await h.connect()
        bystander = await h.connect()

        channel = f"jobs:{uuid.uuid4().hex[:8]}"
        assert (await ask(bystander, {"type": "subscribe", "channels": [channel]}))[
            "data"
        ]["channels"] == [channel]

        for frame, _ in EXACT_FRAME_CASES:
            reply = await ask(attacker, frame)
            assert reply["type"] == "error"

        h.server.broadcast_event(channel, {"type": "probe", "data": {"n": 1}})
        event = await recv(bystander)
        assert event == {"type": "probe", "data": {"n": 1}}
        assert h.server.stats["current_connections"] == 2

    @pytest.mark.asyncio
    async def test_binary_frame_is_ignored_and_connection_stays_usable(
        self, ws_factory
    ):
        """Only TEXT frames are handled: a binary frame draws no reply at all
        (not even an error) and does not close the socket."""
        h = await ws_factory()
        ws = await h.connect()

        await ws.to_app.put(
            {"type": "websocket.receive", "bytes": b"\x00\x01\x02binary garbage"}
        )

        # Frames are read in order, so had the binary frame drawn a reply,
        # it would be the next frame rather than the PING's.
        assert not ws.closed
        assert (await ask(ws, PING))["type"] == "subscribed"
        # The frame was never counted as a message.
        assert h.server.stats["messages_received"] == 1

    @pytest.mark.asyncio
    async def test_a_large_reply_is_never_bought_with_a_large_frame(self, ws_factory):
        """No reply ever echoes an unbounded amount of client text: an error
        is capped at MAX_ERROR_MESSAGE_LENGTH characters, so a big request can
        never buy a bigger response.

        The frame here FITS (a frame that does not is handled a layer lower —
        see TestFrameSizeIsBoundedAtTheFramingLayer); the point is that even a
        legal frame's echoed content is truncated rather than mirrored."""
        h = await ws_factory(max_actions_per_second=10_000)
        ws = await h.connect()

        big_action = "B" * (MAX_MESSAGE_LENGTH // 2)
        reply = await ask(ws, {"type": big_action})
        message = reply["detail"]
        assert message.startswith("Unknown frame type: BBB")
        assert len(message) == MAX_ERROR_MESSAGE_LENGTH
        assert message.endswith("…")

        assert not ws.closed
        assert (await ask(ws, PING))["type"] == "subscribed"

    @pytest.mark.asyncio
    async def test_channel_names_are_length_bounded(self, ws_factory):
        """Channel names become dict keys in server memory, so their length is
        bounded: one character over the limit is refused, exactly the limit is
        accepted, and a 1 MiB name cannot even arrive."""
        h = await ws_factory()
        ws = await h.connect()

        too_long = "C" * (MAX_CHANNEL_NAME_LENGTH + 1)
        reply = await ask(ws, {"type": "subscribe", "channels": [too_long]})
        assert reply["type"] == "error"
        assert reply["detail"] == (
            f"Channel name too long (max {MAX_CHANNEL_NAME_LENGTH} characters)"
        )
        assert h.server.subscriptions == {}
        assert h.server_side().channels == set()

        at_limit = "C" * MAX_CHANNEL_NAME_LENGTH
        reply = await ask(ws, {"type": "subscribe", "channels": [at_limit]})
        assert reply["type"] == "subscribed"
        assert list(h.server.subscriptions) == [at_limit]

        # A name big enough to push its frame over MAX_MESSAGE_LENGTH is
        # refused for the frame's size before it is parsed, so the feed never
        # looks at the name.
        huge = "D" * MAX_MESSAGE_LENGTH
        reply = await ask(ws, {"type": "subscribe", "channels": [huge]})
        assert reply["detail"].startswith("Message too large")
        assert huge not in h.server.subscriptions

    @pytest.mark.asyncio
    async def test_float_job_id_is_rejected_not_truncated(
        self, ws_factory, db_pool, unique_queue
    ):
        """A driver may truncate a float bound to a bigint parameter, so an
        unvalidated ``job_id: N + 0.9`` would cancel job N while reporting
        ``N + 0.9``. The dispatcher validates the id instead: nothing is
        touched and the reply names the problem."""
        h = await ws_factory()
        ws = await h.connect()
        target = await make_job(db_pool, unique_queue, "queued")
        other = await make_job(db_pool, unique_queue, "queued")

        reply = await ask(ws, {"type": "cancel_job", "job_id": target + 0.9})
        assert reply["type"] == "error"
        assert reply["detail"] == "job_id must be an integer"

        assert (await job_row(db_pool, target))["state"] == "queued"
        assert (await job_row(db_pool, other))["state"] == "queued"

    @pytest.mark.asyncio
    async def test_error_stats_count_only_unexpected_failures(self, ws_factory):
        """Exact stats accounting: validation replies are not 'errors',
        unexpected exceptions are."""
        h = await ws_factory(max_actions_per_second=10_000)
        ws = await h.connect()
        assert h.server.stats["messages_sent"] == 1  # welcome frame
        assert h.server.stats["errors"] == 0

        assert (await ask(ws, "{bad json"))["detail"] == "Invalid JSON"
        assert h.server.stats["messages_received"] == 1
        assert h.server.stats["messages_sent"] == 2
        assert h.server.stats["errors"] == 0

        assert (await ask(ws, {"type": "nope"}))["detail"] == (
            "Unknown frame type: nope"
        )
        assert h.server.stats["errors"] == 0

        # Nor is a well-formed-JSON non-message: the shape check answers it,
        # so nothing raises and nothing is counted against the server.
        assert (await ask(ws, "123"))["detail"] == ("Message must be a JSON object")
        assert h.server.stats["errors"] == 0

        # A frame that raises inside handle_message DOES count -- and no
        # hostile frame can still produce one, so it has to be arranged.
        async def explode(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("handler blew up")

        h.server.handle_get_stats = explode  # type: ignore[method-assign]
        assert (await ask(ws, {"type": "get_stats"}))["detail"] == (
            INTERNAL_ERROR_MESSAGE
        )
        assert h.server.stats["errors"] == 1
        assert h.server.stats["messages_received"] == 4


# =============================================================================
# 3. Subscription limits, idempotency, and bookkeeping
# =============================================================================


class TestSubscriptionLimits:
    """max_subscriptions is a per-connection cap on channel count."""

    @pytest.mark.asyncio
    async def test_limit_enforced_and_reported(self, ws_factory):
        h = await ws_factory(max_subscriptions=3)
        ws = await h.connect()

        reply = await ask(ws, {"type": "subscribe", "channels": ["a", "b", "c"]})
        assert reply["type"] == "subscribed"
        assert sorted(reply["data"]["channels"]) == ["a", "b", "c"]

        refused = await ask(ws, {"type": "subscribe", "channels": ["d"]})
        assert refused["type"] == "error"
        assert refused["detail"] == "Max subscriptions exceeded (3)"

        # The refused channel was not partially applied.
        client = h.server_side()
        assert client.channels == {"a", "b", "c"}
        assert "d" not in h.server.subscriptions

    @pytest.mark.asyncio
    async def test_batch_larger_than_limit_is_rejected_whole(self, ws_factory):
        h = await ws_factory(max_subscriptions=3)
        ws = await h.connect()

        refused = await ask(ws, {"type": "subscribe", "channels": ["a", "b", "c", "d"]})
        assert refused["detail"] == "Max subscriptions exceeded (3)"
        assert h.server_side().channels == set()
        assert h.server.subscriptions == {}

    @pytest.mark.asyncio
    async def test_duplicates_count_against_the_limit(self, ws_factory):
        """Documented quirk: the check adds len(channels) without
        de-duplicating, so four copies of one channel trips a limit of three
        even though only one channel would be added."""
        h = await ws_factory(max_subscriptions=3)
        ws = await h.connect()

        refused = await ask(
            ws, {"type": "subscribe", "channels": ["same", "same", "same", "same"]}
        )
        assert refused["detail"] == "Max subscriptions exceeded (3)"
        assert h.server_side().channels == set()

    @pytest.mark.asyncio
    async def test_subscribe_is_idempotent(self, ws_factory):
        h = await ws_factory(max_subscriptions=100)
        ws = await h.connect()

        for _ in range(3):
            reply = await ask(ws, {"type": "subscribe", "channels": ["jobs"]})
            assert reply["data"]["channels"] == ["jobs"]

        client = h.server_side()
        assert client.channels == {"jobs"}
        assert len(h.server.subscriptions["jobs"]) == 1

    @pytest.mark.asyncio
    async def test_a_malformed_job_channel_cannot_stop_the_broadcast_loop(
        self, ws_factory, db_pool
    ):
        """`watch_job` mints `job:<int>`, but `subscribe` takes any string.

        The re-arm pass used to parse those ids OUTSIDE its per-channel try,
        so one anonymous client subscribing to `job:x` raised through the
        broadcast loop's catch-all: no snapshots and no watch re-arming for
        ANY connected client, for as long as that client stayed. Anyone who
        can open a websocket could silence the whole feed with one frame.
        """
        h = await ws_factory(max_subscriptions=100)
        ws = await h.connect()

        reply = await ask(
            ws, {"type": "subscribe", "channels": ["job:x", "job:", "jobs"]}
        )
        assert reply["type"] == "subscribed"

        # The pass must complete and simply skip the unparseable names.
        await h.server._rearm_job_watches()

        assert "job:x" in h.server.subscriptions

    @pytest.mark.asyncio
    async def test_unsubscribe_is_idempotent_and_tolerates_unknown_channels(
        self, ws_factory
    ):
        h = await ws_factory(max_subscriptions=100)
        ws = await h.connect()
        server_ws = h.server_side()

        await ask(ws, {"type": "subscribe", "channels": ["jobs"]})

        reply = await ask(ws, {"type": "unsubscribe", "channels": ["jobs"]})
        assert reply["type"] == "unsubscribed"
        assert reply["data"]["channels"] == ["jobs"]
        assert server_ws.channels == set()
        # The last subscriber leaving takes the channel key with it.
        assert "jobs" not in h.server.subscriptions

        # Unsubscribing twice, and from a channel never subscribed, are both
        # no-ops that still acknowledge (echoing back what was requested).
        for channels in (["jobs"], ["never-subscribed"], []):
            reply = await ask(ws, {"type": "unsubscribe", "channels": channels})
            assert reply["type"] == "unsubscribed"
            assert reply["data"]["channels"] == channels
        assert server_ws.channels == set()
        assert "never-subscribed" not in h.server.subscriptions

    @pytest.mark.asyncio
    async def test_disconnect_drops_every_socket_reference(self, ws_factory):
        """No websocket object survives its connection anywhere in the server
        (a leak here would keep buffers alive and break broadcasts)."""
        h = await ws_factory(max_subscriptions=100)
        ws = await h.connect()
        server_ws = h.server_side()
        channels = [f"ghost:{i}" for i in range(5)]
        await ask(ws, {"type": "subscribe", "channels": channels})
        assert h.server.stats["current_connections"] == 1

        # close() returns once the front's handler for the socket has ended.
        await ws.close()
        assert server_ws not in h.server.clients.values()

        assert h.server.clients == {}
        assert h.server.stats["current_connections"] == 0
        assert not any(
            server_ws in subscribers for subscribers in h.server.subscriptions.values()
        )

        # The channel *keys* go too. Channel names are attacker-chosen, so
        # empty sets left behind would be a memory-growth primitive: subscribe
        # to max_subscriptions unique names, disconnect, repeat.
        assert h.server.subscriptions == {}
        assert channels  # the channels really were subscribed above

    @pytest.mark.asyncio
    async def test_repeated_connect_subscribe_disconnect_does_not_grow_state(
        self, ws_factory
    ):
        """The growth loop, run five times: every round adds 20 fresh channel
        names and every round leaves the server with nothing."""
        h = await ws_factory(max_subscriptions=100)

        for round_no in range(5):
            ws = await h.connect()
            server_ws = h.server_side()
            names = [f"ghost:{round_no}:{i}" for i in range(20)]
            await ask(ws, {"type": "subscribe", "channels": names})
            assert sorted(h.server.subscriptions) == sorted(names)

            await ws.close()
            assert server_ws not in h.server.clients.values()
            assert h.server.subscriptions == {}
            assert h.server.clients == {}

    @pytest.mark.asyncio
    async def test_broadcast_reaches_only_subscribers(self, ws_factory):
        h = await ws_factory(max_subscriptions=100)
        subscriber = await h.connect()
        outsider = await h.connect()

        await ask(subscriber, {"type": "subscribe", "channels": ["queues:x"]})
        h.server.broadcast_event(
            "queues:x", {"type": "queue_stats", "data": {"queue": "x"}}
        )

        assert (await recv(subscriber))["type"] == "queue_stats"
        # Frames reach a socket in order: had the outsider been sent the
        # event, it would be the next frame rather than the PING's reply.
        assert (await ask(outsider, PING))["type"] == "subscribed"


# =============================================================================
# 4. THE MUTATION BOUNDARY
# =============================================================================


class TestMutationBoundary:
    """Executable specification of the websocket authorization model.

    A socket is admitted only for a signed-in account holding
    ``jobs.view`` (section 6), and the upgrade names the account
    (``ClientConnection.user``). What it may then do is the account's RBAC:
    the three writes (:data:`live_feed.OPERATOR_ACTIONS`) take
    ``jobs.operate``, like the admin API's actions; everything else
    is a viewer's. ``ClientConnection.uid`` (the multi-tenancy field) is
    still never populated: every signed-in operator acts on every tenant's
    jobs, so these tests assert what such an operator CAN do rather than
    treating it as a defect.

    Blast radius, proven job-by-job below. An operator's socket can:

    * ``cancel_job`` — cancel any queued/waiting job outright, and set
      ``cancel_requested`` on any claimed/running job, for any queue and any
      ``uid``.
    * ``rerun_job`` — requeue any job in state dead-lettered, cancelled **or
      finished**. Re-running a *successfully finished* job is a duplicate side
      effect (re-charge, re-send, re-deliver); note the HTTP admin API refuses
      this (dead_lettered/cancelled only), so the websocket surface is strictly more
      permissive than the admin surface.
    * ``set_priority`` — set any queued/waiting job's priority to any int32
      at or under the ceiling, so any job can jump ahead of or behind every
      other job.

    A viewer's socket can:

    * ``get_stats`` — read every queue name, its paused flag and its
      concurrency/rate limits, the live worker count, and the feed's own
      counters.
    * ``subscribe`` — receive the aggregate dashboard snapshot, including
      every queue name, its depth, backlog age, paused flag and recent
      outcome counts, for every tenant.
    * ``watch_job`` — follow ANY job id to its terminal state, and in doing so
      WRITE ``jorb.awaited`` on another tenant's row. That write is the only
      database mutation on the read surface; it is idempotent, invisible to
      job semantics, and its sole effect is to make that job's completion
      emit a notification.

    Neither can create jobs, delete jobs or rows, pause/resume queues, or
    touch schedules — those actions simply do not exist in the dispatcher
    (asserted in ``test_no_other_actions_exist``); they are the admin API's.
    """

    @pytest.mark.asyncio
    async def test_the_socket_names_its_account(self, ws_factory):
        """The upgrade admitted a signed-in account and the feed holds it;
        the tenancy field is empty."""
        h = await ws_factory()
        await h.connect()

        client = h.server_side()
        assert client.user is not None and client.user.is_authenticated
        assert client.may_operate
        assert client.uid is None, "no code path sets a tenant on a client"
        assert client.channels == set()
        assert h.server.stats["total_connections"] == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action", sorted(live_feed.OPERATOR_ACTIONS))
    async def test_a_viewer_cannot_act(self, ws_factory, db_pool, unique_queue, action):
        """The writes are refused for a viewer by name, and write nothing."""
        h = await ws_factory()
        ws = await h.connect(Role.VIEWER)
        assert not h.server_side().may_operate
        job_id = await make_job(db_pool, unique_queue, "dead_lettered")
        before = await job_row(db_pool, job_id)

        reply = await ask(ws, {"type": action, "job_id": job_id, "priority": 5})
        assert reply["type"] == "error"
        assert reply["detail"] == (f"Permission denied: {action} requires {OPERATE}")
        after = await job_row(db_pool, job_id)
        assert (after["state"], after["priority"], after["cancel_requested"]) == (
            before["state"],
            before["priority"],
            before["cancel_requested"],
        )

    @pytest.mark.asyncio
    async def test_a_viewer_reads_and_watches(self, ws_factory, db_pool, unique_queue):
        h = await ws_factory()
        ws = await h.connect(Role.VIEWER)
        job_id = await make_job(db_pool, unique_queue, "queued")

        assert (await ask(ws, {"type": "get_stats"}))["type"] == "stats"
        assert (await ask(ws, {"type": "subscribe", "channels": ["jobs"]}))[
            "type"
        ] == "subscribed"
        assert (await ask(ws, {"type": "watch_job", "job_id": job_id}))[
            "type"
        ] == "watching"

    @pytest.mark.asyncio
    async def test_cancel_job_kills_another_tenants_queued_job(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "queued", uid=4242)

        reply = await ask(ws, {"type": "cancel_job", "job_id": job_id})
        assert reply["type"] == "job_cancelled"
        assert reply["data"] == {
            "job_id": job_id,
            "state": "cancelled",
            "cancel_requested": False,
        }

        row = await job_row(db_pool, job_id)
        assert row["state"] == "cancelled"
        assert row["uid"] == 4242  # ownership was never consulted
        assert row["finished_at"] is not None

    @pytest.mark.asyncio
    async def test_cancel_job_interrupts_another_tenants_running_job(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "running", uid=99)

        reply = await ask(ws, {"type": "cancel_job", "job_id": job_id})
        assert reply["data"] == {
            "job_id": job_id,
            "state": "running",
            "cancel_requested": True,
        }

        row = await job_row(db_pool, job_id)
        assert row["state"] == "running"
        assert row["cancel_requested"] is True

    @pytest.mark.asyncio
    async def test_cancel_job_refuses_terminal_states(
        self, ws_factory, db_pool, unique_queue
    ):
        """Bounding the radius: terminal jobs are not cancellable."""
        h = await ws_factory()
        ws = await h.connect()
        for state in ("finished", "dead_lettered", "cancelled"):
            job_id = await make_job(db_pool, unique_queue, state)
            reply = await ask(ws, {"type": "cancel_job", "job_id": job_id})
            assert reply["type"] == "error"
            assert reply["detail"] == (
                f"Job {job_id} is {state}: it already has its outcome"
            )
            assert (await job_row(db_pool, job_id))["state"] == state

    @pytest.mark.asyncio
    async def test_rerun_job_reruns_a_successfully_finished_job(
        self, ws_factory, db_pool, unique_queue
    ):
        """The widest mutation on this surface: an anonymous client can make a
        completed job run again (the HTTP admin API forbids this)."""
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "finished", uid=7)

        reply = await ask(ws, {"type": "rerun_job", "job_id": job_id})
        assert reply["type"] == "job_rerun"
        # `fresh` states the mode: the dashboard's rerun is a restart, not a
        # resume, and the payload must say which one happened.
        assert reply["data"] == {"job_id": job_id, "state": "queued", "fresh": True}

        row = await job_row(db_pool, job_id)
        assert row["state"] == "queued"

    @pytest.mark.asyncio
    async def test_rerun_job_requeues_crashed_and_resets_the_error_budget(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "dead_lettered", error_count=9)

        reply = await ask(ws, {"type": "rerun_job", "job_id": job_id})
        # `fresh` states the mode: the dashboard's rerun is a restart, not a
        # resume, and the payload must say which one happened.
        assert reply["data"] == {"job_id": job_id, "state": "queued", "fresh": True}

        row = await job_row(db_pool, job_id)
        assert row["state"] == "queued"
        assert row["error_count"] == 0

    @pytest.mark.asyncio
    async def test_rerun_job_refuses_in_flight_states(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        for state in ("queued", "claimed", "running"):
            job_id = await make_job(db_pool, unique_queue, state)
            reply = await ask(ws, {"type": "rerun_job", "job_id": job_id})
            assert reply["type"] == "error"
            assert reply["detail"].startswith(f"Job {job_id} is {state}: ")
            assert (await job_row(db_pool, job_id))["state"] == state

    @pytest.mark.asyncio
    async def test_adjust_priority_reorders_another_tenants_queue(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "queued", uid=1234)

        # Lower priority = more urgent: int32 minimum jumps the whole queue.
        reply = await ask(
            ws,
            {"type": "set_priority", "job_id": job_id, "priority": -(2**31)},
        )
        assert reply["type"] == "priority_set"
        assert reply["data"] == {
            "job_id": job_id,
            "priority": -(2**31),
            "app_version": None,
        }
        assert (await job_row(db_pool, job_id))["priority"] == -(2**31)

        # And back to the least urgent value that is still *claimable*: the
        # ceiling itself. int32's maximum is no longer reachable from here.
        await ask(
            ws,
            {
                "type": "set_priority",
                "job_id": job_id,
                "priority": DEFAULT_PRIORITY_CEILING,
            },
        )
        assert (await job_row(db_pool, job_id))["priority"] == DEFAULT_PRIORITY_CEILING

    @pytest.mark.asyncio
    async def test_adjust_priority_refuses_above_the_worker_ceiling(
        self, ws_factory, db_pool, unique_queue
    ):
        """An operator cannot push a job out of every worker's reach.

        Above the ceiling `jorb_claim()` never takes the job: it would sit
        `queued` forever with no error, no retry and no dead letter entry -- a
        deletion that looks like a demotion. The refusal has to be an error
        frame, not a dropped message, or the dashboard shows success.
        """
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "queued")

        reply = await ask(
            ws,
            {
                "type": "set_priority",
                "job_id": job_id,
                "priority": DEFAULT_PRIORITY_CEILING + 1,
            },
        )
        assert reply["type"] == "error"
        assert reply["detail"] == priority_ceiling_error(DEFAULT_PRIORITY_CEILING + 1)
        # The whole message arrives: an error longer than the reply bound
        # would be cut off exactly where it explains the inverted ordering.
        assert len(reply["detail"]) <= MAX_ERROR_MESSAGE_LENGTH
        assert (await job_row(db_pool, job_id))["priority"] == 100

        # The mirror: the ceiling itself is still an allowed value.
        allowed = await ask(
            ws,
            {
                "type": "set_priority",
                "job_id": job_id,
                "priority": DEFAULT_PRIORITY_CEILING,
            },
        )
        assert allowed["type"] == "priority_set"
        assert allowed["data"] == {
            "job_id": job_id,
            "priority": DEFAULT_PRIORITY_CEILING,
            "app_version": None,
        }
        assert (await job_row(db_pool, job_id))["priority"] == DEFAULT_PRIORITY_CEILING

    @pytest.mark.asyncio
    async def test_adjust_priority_ceiling_is_declared_not_assumed(
        self, ws_factory, db_pool, unique_queue
    ):
        """A fleet running `hyper jobs worker --priority-ceiling 5000` says so once, here, and the
        dashboard's ceiling moves with it -- the constant is imported from
        the client, never re-declared, so the two doors cannot drift."""
        h = await ws_factory(priority_ceiling=5000)
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "queued")

        allowed = await ask(
            ws,
            {"type": "set_priority", "job_id": job_id, "priority": 5000},
        )
        assert allowed["type"] == "priority_set"
        assert (await job_row(db_pool, job_id))["priority"] == 5000

        refused = await ask(
            ws,
            {"type": "set_priority", "job_id": job_id, "priority": 5001},
        )
        assert refused["type"] == "error"
        assert refused["detail"] == priority_ceiling_error(5001, 5000)
        assert (await job_row(db_pool, job_id))["priority"] == 5000

    @pytest.mark.asyncio
    async def test_adjust_priority_only_touches_pending_jobs(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        for state in ("running", "finished", "dead_lettered"):
            job_id = await make_job(db_pool, unique_queue, state)
            reply = await ask(
                ws,
                {"type": "set_priority", "job_id": job_id, "priority": 1},
            )
            assert reply["type"] == "error"
            assert reply["detail"] == (
                f"Job {job_id} is {state}: only a queued or waiting job's claim "
                "gates are edited"
            )
            assert (await job_row(db_pool, job_id))["priority"] == 100

    @pytest.mark.asyncio
    async def test_get_stats_discloses_the_whole_topology(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        ws = await h.connect()
        conn = db_pool
        await conn.execute(
            """
            INSERT INTO jorb_queue (name, paused, max_active_jobs, rate_limit)
            VALUES ($1, TRUE, 5, 100)
            """,
            unique_queue,
        )
        await conn.execute("""
            INSERT INTO jorb_worker (host, pid, queue)
            VALUES ('secret-host-1', 4321, 'default')
        """)

        reply = await ask(ws, {"type": "get_stats"})
        assert reply["type"] == "stats"
        data = reply["data"]
        assert data["queues"][unique_queue] == {
            "paused": True,
            "max_active_jobs": 5,
            "rate_limit": 100,
        }
        assert data["workers_live"] == 1
        assert data["server"]["total_connections"] == 1
        assert set(data["client"]) == {"connected_at", "channels", "actions_remaining"}

    @pytest.mark.asyncio
    async def test_subscribe_streams_another_tenants_queue_depths(
        self, ws_factory, db_pool, unique_queue
    ):
        """An anonymous subscriber to `queues:<victim>` receives that queue's
        depths, backlog age and paused flag on every poll interval.

        This is what the deleted per-transition firehose became: aggregates,
        not job ids and job classes. The disclosure is narrower than it was —
        queue *names* and *volumes* rather than individual jobs — but it is
        still every tenant's, to anyone who can open a socket.
        """
        h = await ws_factory(snapshot_interval_seconds=0.05)
        ws = await h.connect()

        reply = await ask(
            ws, {"type": "subscribe", "channels": [f"queues:{unique_queue}"]}
        )
        assert reply["type"] == "subscribed"
        assert reply["data"]["channels"] == [f"queues:{unique_queue}"]

        await make_job(db_pool, unique_queue, "queued", job_name="VictimJob", uid=555)

        feed = asyncio.create_task(h.server.snapshot_broadcast())
        try:
            event = await recv(ws, timeout=10.0)
        finally:
            feed.cancel()

        assert event["type"] == "queue_stats"
        assert event["data"]["queue"] == unique_queue
        assert event["data"]["queued"] == 1
        assert event["data"]["backlog_depth"] == 1
        assert event["data"]["paused"] is False

    @pytest.mark.asyncio
    async def test_watch_job_marks_another_tenants_row_awaited(
        self, ws_factory, db_pool, unique_queue
    ):
        """`watch_job` is the only per-job feed, and it WRITES to get it.

        Registering the watch sets `jorb.awaited` on the target row — that
        flag is the demand gate `jorb_done_notify` tests, so without the write
        there would be no notification at all. Anyone can do it to any job.
        """
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "running", uid=777)

        reply = await ask(ws, {"type": "watch_job", "job_id": job_id})
        assert reply["type"] == "watching"
        assert reply["data"] == {
            "job_id": job_id,
            "channel": f"job:{job_id}",
            "state": "running",
        }

        conn = db_pool
        assert (
            await conn.query_val("SELECT awaited FROM jorb WHERE id = $1", job_id)
            is True
        )

    @pytest.mark.asyncio
    async def test_no_other_actions_exist(self, ws_factory, db_pool):
        """The reachable action set is exactly eight verbs. Anything else — job
        creation, deletion, queue control, schedule management, SQL — is not
        dispatched, and nothing is written to the database while trying."""
        h = await ws_factory(max_actions_per_second=10_000)
        ws = await h.connect()
        conn = db_pool
        before = await conn.query_val("SELECT COUNT(*) FROM jorb")

        for action in (
            "enqueue",
            "enqueue_job",
            "create_job",
            "delete_job",
            "pause_queue",
            "resume_queue",
            "create_schedule",
            "delete_schedule",
            "query",
            "sql",
            "eval",
            "shutdown",
            "SUBSCRIBE",
        ):
            reply = await ask(ws, {"type": action, "job_id": 1, "queue": "x"})
            assert reply["type"] == "error"
            assert reply["detail"] == f"Unknown frame type: {action}"

        conn = db_pool
        assert await conn.query_val("SELECT COUNT(*) FROM jorb") == before

    def test_dispatcher_action_set_is_exactly_documented(self):
        """Guard the spec above against silent growth: handle_message
        dispatches out of ACTIONS, and ACTIONS is exactly these verbs."""
        assert set(ACTIONS) == {
            "subscribe",
            "unsubscribe",
            "watch_job",
            "unwatch_job",
            "cancel_job",
            "rerun_job",
            "set_priority",
            "get_stats",
        }


# =============================================================================
# 5. Notification task bounding
# =============================================================================


class TestNotificationTaskBounding:
    """`handle_notification` fires tasks from a sync LISTEN-hub receiver; the set
    of in-flight tasks is what keeps them alive and what bounds them."""

    @pytest.mark.asyncio
    async def test_saturated_task_set_drops_notifications(self, database):
        """With max_pending_notifications real tasks parked, further
        notifications are dropped rather than queued — and the set drains back
        to empty once they finish (no task-handle leak)."""
        server = LiveFeed(database)
        server.max_pending_notifications = 50

        gate = asyncio.Event()
        processed: list[str] = []

        async def parked(channel: str, payload: str) -> None:
            await gate.wait()
            processed.append(payload)

        server.process_notification = parked  # type: ignore[method-assign]

        payloads = [
            json.dumps({"install": server.install, "id": i, "state": "finished"})
            for i in range(70)
        ]
        for payload in payloads:
            server.handle_notification("jorb_done", payload)
            # Tasks cannot start until we await, so the set fills up.
        assert len(server._notification_tasks) == 50

        # Let the parked tasks finish.
        gate.set()
        await wait_until(
            lambda: asyncio.sleep(0, result=not server._notification_tasks),
            timeout=5.0,
            what="notification task set drains",
        )

        assert server._notification_tasks == set()
        assert processed == payloads[:50]
        assert len(processed) == 50  # the last 20 were dropped, not buffered

    @pytest.mark.asyncio
    async def test_completed_tasks_are_discarded_from_the_set(self, database):
        """Every completed task removes its own handle, so a long-lived server
        does not accumulate them."""
        server = LiveFeed(database)

        for i in range(200):
            server.handle_notification(
                "jorb_done",
                json.dumps({"install": server.install, "id": i, "state": "finished"}),
            )
        assert len(server._notification_tasks) == 200

        await wait_until(
            lambda: asyncio.sleep(0, result=not server._notification_tasks),
            timeout=5.0,
            what="notification task set drains",
        )
        assert server._notification_tasks == set()
        assert server.stats["events_received"] == 200
        assert server.stats["errors"] == 0

    @pytest.mark.asyncio
    async def test_dropped_notifications_do_not_break_later_ones(self, database):
        """After a flood is dropped, the server still processes new events."""
        server = LiveFeed(database)
        server.max_pending_notifications = 5

        gate = asyncio.Event()

        async def parked(channel: str, payload: str) -> None:
            await gate.wait()

        original = server.process_notification
        server.process_notification = parked  # type: ignore[method-assign]
        for i in range(20):
            server.handle_notification(
                "jorb_done",
                json.dumps({"install": server.install, "id": i, "state": "finished"}),
            )
        assert len(server._notification_tasks) == 5
        gate.set()
        await wait_until(
            lambda: asyncio.sleep(0, result=not server._notification_tasks),
            timeout=5.0,
            what="notification task set drains",
        )

        server.process_notification = original  # type: ignore[method-assign]
        server.handle_notification(
            "jorb_done",
            json.dumps({"install": server.install, "id": 999, "state": "finished"}),
        )
        await wait_until(
            lambda: asyncio.sleep(0, result=not server._notification_tasks),
            timeout=5.0,
            what="notification task set drains",
        )
        assert server.stats["events_received"] == 1


# =============================================================================
# 6. Who may connect, and front-wide resource bounds
#
# The upgrade is decided BEFORE the handshake: who the session is, whether it
# may see the feed, whether the front has room. The rate limiter above bounds
# what ONE connection can cost; these bound who gets one at all, how many
# there are, and the size of a frame.
# =============================================================================


def _frame_of_exactly(size: int) -> str:
    """A one-key JSON object whose serialization is exactly `size` bytes."""
    frame = json.dumps({"type": "A" * size})
    return json.dumps({"type": "A" * (2 * size - len(frame))})


class TestWhoMayConnect:
    """A socket is admitted only for a signed-in account holding
    ``jobs.view`` -- the platform's session and RBAC, evaluated by
    the upgrade guard before the 101, so a refusal is an HTTP status the
    client, every proxy and every rate limiter can see."""

    @pytest.mark.asyncio
    async def test_an_anonymous_upgrade_is_401(self, front: FrontHarness):
        with pytest.raises(SocketRefused) as refused:
            await front.connect(None)
        assert refused.value.status == 401
        assert front.feed.clients == {}

    @pytest.mark.asyncio
    async def test_an_account_without_the_role_is_403(self, front: FrontHarness):
        with pytest.raises(SocketRefused) as refused:
            await front.connect(await front.client(Role.NONE))
        assert refused.value.status == 403
        assert front.feed.clients == {}

    @pytest.mark.asyncio
    async def test_a_forged_session_cookie_is_401(self, front: FrontHarness):
        """A cookie the front did not sign names nobody."""
        signed_in = await front.client(Role.OPERATOR)
        name = get_setting("SESSION_COOKIE_NAME")
        forged = signed_in.cookie(name)[::-1]
        with pytest.raises(SocketRefused) as refused:
            await front.connect_with_cookie(f"{name}={forged}")
        assert refused.value.status == 401

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
    async def test_a_viewer_or_an_operator_is_admitted(
        self, front: FrontHarness, role: Role
    ):
        socket = await front.connect(await front.client(role))
        assert (await recv(socket))["type"] == "connected"


class TestFrameSizeIsBounded:
    """MAX_MESSAGE_LENGTH: the character bound a frame meets once it is
    through the transport (the native server refuses one over its
    ``WS_MAX_MESSAGE_SIZE`` while framing it, with 1009). A frame over it is
    refused before it is parsed, metered and counted like every refusal; a
    frame at it is answered normally."""

    @pytest.mark.asyncio
    async def test_an_oversized_frame_is_refused_unparsed(self, ws_factory):
        h = await ws_factory()
        ws = await h.connect()

        reply = await ask(ws, _frame_of_exactly(MAX_MESSAGE_LENGTH + 1))

        assert reply["type"] == "error"
        assert reply["detail"].startswith("Message too large")
        assert h.server_side().actions_remaining == h.server.max_actions_per_second - 1
        assert not ws.closed

    @pytest.mark.asyncio
    async def test_a_frame_at_exactly_the_limit_is_accepted(self, ws_factory):
        """The bound is not off by one: MAX_MESSAGE_LENGTH characters is
        legal, and the frame is answered normally."""
        h = await ws_factory()
        ws = await h.connect()

        frame = _frame_of_exactly(MAX_MESSAGE_LENGTH)
        assert len(frame) == MAX_MESSAGE_LENGTH
        reply = await ask(ws, frame)

        assert reply["type"] == "error"
        assert reply["detail"].startswith("Unknown frame type: AAA")
        assert not ws.closed
        assert h.server.stats["messages_received"] == 1


class TestConnectionCountIsBounded:
    """MAX_CLIENTS: the per-client rate limit says nothing about N clients.

    Every accepted connection is a task, an outbox and a row in ``clients``;
    nothing above this line stops a signed-in caller from opening as many as
    the process has file descriptors for.
    """

    @pytest.mark.asyncio
    async def test_a_connection_beyond_the_cap_is_refused_at_the_handshake(
        self, ws_factory
    ):
        h = await ws_factory(max_clients=2)
        first = await h.connect()
        await h.connect()

        with pytest.raises(SocketRefused) as refused:
            await h.connect()
        assert refused.value.status == 503

        # The two accepted connections are untouched by the refusal.
        assert h.server.stats["current_connections"] == 2
        assert (await ask(first, PING))["type"] == "subscribed"

    @pytest.mark.asyncio
    async def test_a_disconnect_releases_its_slot(self, ws_factory):
        """The cap counts LIVE connections, so a client that leaves makes room
        for the next one -- otherwise the front refuses everyone forever after
        its first MAX_CLIENTS visitors."""
        h = await ws_factory(max_clients=1)
        first = await h.connect()

        with pytest.raises(SocketRefused):
            await h.connect()

        # close() returns once the front's handler for the socket has ended.
        await first.close()
        assert h.server.clients == {}

        second = await h.connect()
        assert (await ask(second, PING))["type"] == "subscribed"

    @pytest.mark.asyncio
    async def test_the_default_cap_is_the_documented_one(self, ws_factory):
        h = await ws_factory()
        assert h.server.max_clients == MAX_CLIENTS == 100


class TestInternalErrorsAreOpaqueToClients:
    """A failing handler must not read the schema out to whoever asked, signed
    in or not.

    PostgreSQL's messages quote the SQL, the relation and the column that failed.
    Those go to the LOG; the client is told that it failed.
    """

    @pytest.mark.asyncio
    async def test_a_failing_query_does_not_echo_the_database_error(
        self, ws_factory, db_pool, unique_queue, monkeypatch
    ):
        h = await ws_factory()
        ws = await h.connect()
        job_id = await make_job(db_pool, unique_queue, "queued")

        # A real driver failure, from a real query, naming a real column.
        monkeypatch.setattr(
            live_feed,
            "WATCH_JOB_SQL",
            "SELECT jorb.no_such_column FROM jorb WHERE id = $1",
        )

        with captured_log("ERROR") as logged:
            reply = await ask(ws, {"type": "watch_job", "job_id": job_id})

        assert reply["type"] == "error"
        assert reply["detail"] == (f"Failed to watch job. {INTERNAL_ERROR_MESSAGE}")
        assert "no_such_column" not in reply["detail"]
        # The operator still gets the detail, on the server side.
        assert any("no_such_column" in line for line in logged), logged

    @pytest.mark.asyncio
    async def test_an_unhandled_handler_error_does_not_echo_its_exception(
        self, ws_factory
    ):
        """The catch-all in handle_text_frame used to send `Error: {e}`, which
        is whatever the deepest frame happened to say."""
        h = await ws_factory()
        ws = await h.connect()

        async def explode(*args: Any, **kwargs: Any) -> None:
            raise ProgrammingError(
                "column jorb.secret_column does not exist", sqlstate="42703"
            )

        monkeypatch_target = h.server
        monkeypatch_target.handle_get_stats = explode  # type: ignore[method-assign]

        with captured_log("ERROR") as logged:
            reply = await ask(ws, {"type": "get_stats"})

        assert reply["type"] == "error"
        assert reply["detail"] == INTERNAL_ERROR_MESSAGE
        assert "secret_column" not in reply["detail"]
        assert any("secret_column" in line for line in logged), logged
        # The connection survives its own internal error.
        assert (await ask(ws, PING))["type"] == "subscribed"


# =============================================================================
# 7. An open socket's account is asked again
#
# The upgrade decides once, before the 101; a dashboard then stays open for
# as long as its tab does. Each action asks who the handshake names NOW, and
# a re-check on an interval disconnects a socket whose account may no longer
# read -- so a session ended or a key revoked reaches a socket already open.
# =============================================================================


class TestAuthorityIsAskedAgain:
    @pytest.mark.asyncio
    async def test_an_ended_session_acts_no_more_on_its_open_socket(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        username = await h.front.account(Role.OPERATOR)
        ws = await h.front.connect(h.front.sign_in(username))
        assert (await recv(ws))["type"] == "connected"
        job_id = await make_job(db_pool, unique_queue, "dead_lettered")

        await end_user_sessions(h.front.account_ids[username])
        reply = await ask(ws, {"type": "rerun_job", "job_id": job_id})

        assert reply["type"] == "error"
        assert reply["detail"] == (f"Permission denied: rerun_job requires {OPERATE}")
        assert (await job_row(db_pool, job_id))["state"] == "dead_lettered"

    @pytest.mark.asyncio
    async def test_a_revoked_key_acts_no_more_on_its_open_socket(
        self, ws_factory, db_pool, unique_queue
    ):
        h = await ws_factory()
        minted = await h.front.mint_key(Role.OPERATOR)
        ws = await h.front.connect_with_key(minted.key)
        assert (await recv(ws))["type"] == "connected"
        job_id = await make_job(db_pool, unique_queue, "queued")

        assert minted.owner.delete(f"/api/keys/{minted.id}").status in (200, 204)
        reply = await ask(ws, {"type": "cancel_job", "job_id": job_id})

        assert reply["type"] == "error"
        assert reply["detail"] == (f"Permission denied: cancel_job requires {OPERATE}")
        assert (await job_row(db_pool, job_id))["state"] == "queued"

    @pytest.mark.asyncio
    async def test_a_reader_whose_session_ended_is_disconnected(self, ws_factory):
        """A socket that only listens sends no action to be refused: the
        interval re-check closes it (1008) and counts it."""
        h = await ws_factory(reauthorize_interval_seconds=0.05)
        username = await h.front.account(Role.VIEWER)
        ws = await h.front.connect(h.front.sign_in(username))
        assert (await recv(ws))["type"] == "connected"
        assert (await ask(ws, {"type": "subscribe", "channels": ["jobs"]}))[
            "type"
        ] == "subscribed"

        await end_user_sessions(h.front.account_ids[username])
        while (await ws.receive(5.0)) is not None:
            pass

        assert ws.close_code == live_feed.CLOSE_AUTHORIZATION_ENDED
        assert h.server.stats["authorization_ended"] == 1


class TestTheCapHoldsUnderConcurrentHandshakes:
    """The guard runs before the 101 and a client registers after it: each
    admitted upgrade takes its place under the cap at once, so handshakes
    arriving together cannot all see room for the last socket."""

    @pytest.mark.asyncio
    async def test_admissions_before_any_socket_registers_stop_at_the_cap(
        self, database: Database, front: FrontHarness
    ):
        feed = LiveFeed(database, max_clients=2)
        admit = live_feed.upgrade_guard(
            feed, SessionAuth.from_settings(), (front_key_auth(),)
        )
        signed_in = await front.client(Role.VIEWER)
        name = get_setting("SESSION_COOKIE_NAME")
        headers = {"host": "testserver", "cookie": f"{name}={signed_in.cookie(name)}"}

        answers = [
            await asyncio.to_thread(admit, "/ws", "", headers, {}) for _ in range(5)
        ]

        assert sum(isinstance(a, UpgradeAdmission) for a in answers) == 2
        assert answers[2:] == [503, 503, 503]
        assert feed.clients == {}
