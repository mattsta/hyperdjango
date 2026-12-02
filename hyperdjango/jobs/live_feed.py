"""The live dashboard feed, on the platform front.

The service's ``HyperApp`` front serves it (:func:`install_live_feed`):

    GET /live    the dashboard page (hyperdjango/jobs/static/live-dashboard.html)
    /ws          the feed, a native WebSocket admitted BEFORE the 101 by the
                 platform's session and RBAC (``websocket_upgrade_guard``):
                 an anonymous upgrade is a 401, an account without
                 ``jobs.view`` a 403, a front at capacity a 503
    GET /api/live  the feed's counters and whether its LISTEN is up

It used to be its own aiohttp server (``pj-ws``), bound to localhost and
authenticating nobody.

WHAT THIS FEED PUSHES, AND WHY IT IS SHAPED THIS WAY

There used to be a ``job_state_change`` NOTIFY: one message per job state
transition, ungated, broadcast to every listener. It is gone, and this module
is where its replacement lives. Two independent reasons killed it:

* **Cost.** Committing a transaction that issued a NOTIFY takes a GLOBAL
  exclusive lock held through fsync, so notifying commits serialise against
  each other. The lock is per COMMIT, so ONE ungated channel costs as much as
  six -- every other channel in the schema is demand-gated, which made this
  one the entire remaining bill. Deleting it is worth 2.6-2.9x on the
  completion path (measured across runs; pyjobby_tests/test_notify_gating.py
  rebuilds the deleted trigger so the "before" number stays measurable).
* **Usefulness.** At the reference workload (1M jobs/hour) it is ~830
  individual transitions per second. No dashboard renders that and no human
  reads it. A dashboard wants aggregates.

It could not simply be *gated* like the others: a gate trades a notification
for the consumer's polling fallback, and this consumer -- a browser -- has no
fallback, so gating would have silently DROPPED dashboard events rather than
delaying them.

So the push became a **poll of aggregates**, driven here:

* one query per :data:`DEFAULT_SNAPSHOT_INTERVAL_SECONDS`, shared by every subscribed
  client. Database cost is O(1) in the number of dashboards AND O(1) in job
  throughput, instead of O(transitions) as before.
* nothing runs at all while nobody is subscribed. The demand principle that
  governs the schema's notification gates governs this loop too.
* the statement is index-backed and bounded by work in flight, never by table
  size -- see :data:`SNAPSHOT_SQL`.

A client that genuinely needs per-job updates asks for THAT JOB (``watch_job``)
rather than tailing every transition; that rides ``jorb_done``, which is gated
on ``jorb.awaited`` and therefore costs a notification only for jobs somebody
actually asked about.

WHERE EACH PART RUNS

The native server runs each socket's handler on one of its WebSocket loops,
in a thread of its own, and the poll and the LISTEN receivers run on the
feed's own platform thread (:meth:`LiveFeed.start`). A socket belongs to one
loop, so nothing sends to it from another: every event for a client -- a
broadcast from the poll, a ``jorb_done`` from the LISTEN hub, the reply to
its own frame -- goes into the client's outbox (a platform ``ChannelBridge``,
bounded and lossy by design: a dashboard wants the latest state), and the
socket's own loop drains it (:meth:`LiveFeed.serve`). The registry of
clients and subscriptions is shared by every thread, so it changes under one
lock.

WHAT THIS MODULE DEPENDS ON, AND WHY IT IS NOT ``AdminAPI``

It imports ``db``, ``client`` and ``lifecycle``, and stops there. This is a
PUSH feed on the platform Database, not an admin surface. So where a read
genuinely IS shared with the admin API -- the queue control rows -- the SQL
moves down into ``db`` as a constant both import
(:data:`db.QUEUE_CONTROLS_SQL`). The writes it offers are the operator verbs
of :mod:`~hyperdjango.jobs.operating` (``cancel_job``, ``rerun_job``,
``set_priority``), each recorded as the socket's actor and answering the
same outcome the admin API does. Those writes --
``cancel_job``, ``rerun_job``, ``set_priority`` -- take
``jobs.operate`` (:data:`OPERATOR_ACTIONS`), exactly as the admin
API's actions do; a viewer's socket subscribes and watches.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Any, Final, Protocol

from hyperdjango import HyperApp, Response
from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.key_auth import KeyPrincipal
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import SessionUser
from hyperdjango.auth.user_api_keys import UserAPIKeyAuth
from hyperdjango.channels import (
    ChannelBridge,
    Message,
    Overflow,
    error_frame,
    frame_time,
    ws_frame,
)
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.guard import (
    HandshakeIdentity,
    Require,
    guard,
    websocket_upgrade_guard,
)
from hyperdjango.keybuilder import injective_join
from hyperdjango.listen import Subscription, listener_stats, on_loop, subscribe
from hyperdjango.logging import logger
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_loads
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.ratelimit import (
    InMemoryRateLimitBackend,
    admit_in_process,
    in_process_limiter,
)
from hyperdjango.request import Request
from hyperdjango.threadstart import isolate_default_executor, platform_thread
from hyperdjango.types import JSONValue
from hyperdjango.websocket import (
    UpgradeAdmission,
    WebSocket,
    WebSocketDisconnect,
    WebSocketUpgradeGuard,
    ZigWebSocket,
)

from . import db
from .access import OPERATE, VIEW
from .db import DEFAULT_LIVENESS_GRACE_SECONDS, DEFAULT_SNAPSHOT_INTERVAL_SECONDS
from .enqueue_rules import DEFAULT_PRIORITY_CEILING, validate_priority
from .lifecycle import IN_FLIGHT_STATES_SQL, TERMINAL_STATES, TERMINAL_STATES_SQL
from .models import JobRecord
from .operating import (
    JobNotFound,
    OperatingRefused,
    cancel_job,
    rerun_job,
    set_priority,
)

# =============================================================================
# Bounds on client-supplied input
#
# Every frame is hostile input, signed in or not. Each of these bounds exists
# because an unbounded value on this surface is an amplification or
# memory-growth primitive, not because of a protocol limit.
# =============================================================================

#: Largest inbound TEXT frame accepted, in characters, checked on the decoded
#: string by handle_text_frame. The native server refuses an oversized frame
#: at the framing layer first (``WS_MAX_MESSAGE_SIZE``, closing with 1009), so
#: this is the bound a frame inside the platform's own limit meets.
MAX_MESSAGE_LENGTH = 64 * 1024
#: How many sockets one front accepts at once. The per-client rate limit
#: bounds what ONE connection can cost; nothing in it bounds N connections,
#: and every accepted connection is a task, an outbox and a row in
#: ``clients``/``subscriptions``. Beyond this the upgrade is refused with 503
#: before the handshake -- an answer the client can act on.
MAX_CLIENTS = 100
#: Seconds an upgrade the guard admitted holds its place under
#: :attr:`LiveFeed.max_clients` while its socket is being accepted. The guard
#: runs before the 101 and the client is registered after it, so without the
#: place N handshakes arriving together would all see room for one; a place
#: whose socket never arrives (the client left mid-handshake) lapses.
ADMISSION_HOLD_SECONDS: Final = 10.0
#: Seconds between re-checks of an open socket's account. The upgrade decides
#: once; an account whose session ends, whose key is revoked or expires, or
#: who loses ``jobs.view`` is disconnected within this (and refused at once
#: on its next action, which asks again).
DEFAULT_REAUTHORIZE_INTERVAL_SECONDS: Final = 30.0
#: The close code of a socket whose account no longer may read the feed
#: (RFC 6455 1008, policy violation).
CLOSE_AUTHORIZATION_ENDED: Final = 1008
#: Longest channel name accepted. Channel names become dict keys in
#: ``LiveFeed.subscriptions``, so their length is server memory.
MAX_CHANNEL_NAME_LENGTH = 255
#: Error replies quote client-supplied text (an unknown action, a channel
#: name); truncating bounds the reply so a big frame cannot amplify.
MAX_ERROR_MESSAGE_LENGTH = 200
#: Events one client's outbox holds before the oldest is dropped. A dashboard
#: wants the latest state, so a client that cannot keep up loses the stale
#: snapshot, not the connection (``Overflow.DROP_OLDEST``).
MAX_PENDING_EVENTS = 1000
#: What a client is told when a handler raises. Server-side failures are
#: reported to the LOG with their exception text and to the client with this:
#: the exception is usually the driver's, and a driver error quotes the SQL,
#: the relation and the column that failed -- a schema readout no client of
#: the dashboard needs.
INTERNAL_ERROR_MESSAGE = "Internal server error — see the server log"

#: Where the live dashboard page is served (the front, ``hyper jobs ws``
#: serves it at ``/``).
LIVE_DASHBOARD_PATH: Final = "/live"

#: The largest job id ``jorb.id`` holds (BIGSERIAL), read from the model.
JOB_ID_CEILING: Final = row_id_ceiling(JobRecord)
#: ``jorb.priority`` is INTEGER.
INT4_MIN, INT4_MAX = INTEGER_COLUMN_RANGES["INTEGER"]

#: The dashboard page :func:`install_live_feed` serves at ``/live``.
#:
#: It lives INSIDE the package, addressed the way models.py addresses its
#: function bodies, so it is present wherever the front is, and it reaches the
#: feed by deriving the URL from its own origin rather than from a constant
#: somebody has to edit.
DASHBOARD_HTML = files("hyperdjango.jobs") / "static" / "live-dashboard.html"

# =============================================================================
# The aggregate snapshot: what replaced the per-transition firehose
# =============================================================================

#: Channel a client subscribes to for the whole-system aggregate snapshot.
#: It keeps the name the per-transition feed used, because it answers the same
#: question ("what is happening across all jobs") with a shape a dashboard can
#: actually render.
SNAPSHOT_CHANNEL = "jobs"
#: Prefix of the per-queue channels that receive the per-queue slice of the
#: same snapshot.
QUEUE_CHANNEL_PREFIX = "queues:"
#: Prefix of the per-job channels created by ``watch_job``.
JOB_CHANNEL_PREFIX = "job:"

#: The PostgreSQL NOTIFY channels this server LISTENs on. The names come from
#: :mod:`hyperdjango.jobs.db`, which declares the channels hyperdjango/jobs/models.py JORB_NOTIFY
#: emits, because PostgreSQL accepts LISTEN on any string: a name nothing
#: NOTIFYs does not fail, it just never fires -- and a client that subscribed
#: to the events it was supposed to carry waits forever. ``queue_alert`` was
#: exactly that, and is gone.
LISTEN_CHANNELS: Final = (db.CHANNEL_DONE, db.CHANNEL_SCHEDULE_EXECUTED)

#: Seconds between snapshots (``db.DEFAULT_SNAPSHOT_INTERVAL_SECONDS``, imported
#: above). A dashboard does not need faster, and this is the whole database
#: cost of the feed: one query per interval however many dashboards are open
#: and however many jobs are running. The old firehose had no such bound -- it
#: cost one NOTIFY per transition, forever upward.
#: How far back the snapshot's terminal-outcome counts look. Recent outcomes,
#: not all of history: "count everything" is hundreds of millions of rows at
#: the reference workload, and this runs every second.
DEFAULT_SNAPSHOT_WINDOW_SECONDS = 60.0

#: The ONE statement a snapshot issues.
#:
#: Every arm is an index-backed shape lifted from code that was already
#: measured for exactly this purpose, so the plan is known rather than hoped
#: for (pyjobby_tests/test_ws_snapshot.py EXPLAINs this exact string and fails on a
#: sequential scan):
#:
#:   backlog   admin_api.backlog_stats  -- jorb_claim_idx, index-only. Depth
#:                                         AND head-of-queue age; claimable
#:                                         only, so work scheduled for next
#:                                         week is not reported as backlog.
#:   scheduled the complement of that predicate on the same index: queued but
#:                                         not yet due. backlog + scheduled is
#:                                         every queued job, which is what
#:                                         PROM_SQL_LIVE_STATES arm 1 counts --
#:                                         split in two here because BOTH
#:                                         halves then carry an index
#:                                         condition, and a bare index-only
#:                                         scan with no condition is exactly
#:                                         the shape a planner abandons for a
#:                                         sequential scan.
#:   inflight  admin_api.inflight_stats -- jorb_inflight_idx, index-only, and
#:                                         bounded by the worker fleet.
#:   waiting   PROM_SQL_LIVE_STATES arm 3 -- jorb_waitfor_*_idx.
#:   recent    metrics.PROM_SQL_TERMINAL_RECENT -- the COALESCE(finished,
#:                                         updated_at) predicate is what
#:                                         jorb_retention_idx is BUILT on;
#:                                         filtering bare `finished` matches
#:                                         no index and reads the heap of
#:                                         every job ever run.
#:   queue     metrics.PROM_SQL_QUEUE_PAUSED -- control rows, so a paused
#:                                         queue with nothing pending still
#:                                         appears.
#:   workers   metrics.PROM_SQL_WORKERS_LIVE -- jorb_worker_live_idx.
#:
#: Written as a UNION ALL rather than one grouped scan for the reason spelled
#: out over PROM_SQL_LIVE_STATES: a single predicate spanning several states
#: matches none of the partial indexes and collapses into a sequential scan.
#: Each arm gets its own index; the union is what keeps them.
#:
#: :data:`hyperdjango.jobs.db.QUEUE_STATS_SQL` is the semantic contract these counts
#: answer to (queued = claimable now, scheduled = deferred and NOT backlog,
#: terminal states windowed); this string stays separate only because its
#: plan is pinned and it carries the kind/age columns the snapshot needs.
# f-string ONLY for module constants from lifecycle.py, never user input: the
# terminal and in-flight state lists have to be the same literals as
# everywhere else (and as the partial indexes) or the surfaces disagree the
# day either declaration changes.
#
# The liveness grace used to be interpolated here too and is now BOUND ($2):
# it is the deployment's `liveness_grace_seconds`, not a constant, so a value
# baked in at import could not be the one this server was constructed with.
# Binding costs nothing on the plan -- `jorb_worker_live_idx` is partial on
# `shutdown_at IS NULL` (spelled out below) and ordered on `last_seen_at`, so the
# threshold is a range condition on the index key either way.
SNAPSHOT_SQL = f"""
    SELECT 'backlog'::text AS kind, queue, 'queued'::text AS state,
           COUNT(*)::bigint AS n,
           EXTRACT(EPOCH FROM (now() - MIN(run_at)))::float8 AS age
      FROM jorb WHERE state = 'queued' AND run_at <= now()
     GROUP BY queue
    UNION ALL
    SELECT 'scheduled', queue, 'scheduled', COUNT(*)::bigint, NULL::float8
      FROM jorb WHERE state = 'queued' AND run_at > now()
     GROUP BY queue
    UNION ALL
    SELECT 'inflight', queue, state::text, COUNT(*)::bigint,
           EXTRACT(EPOCH FROM (now() - MIN(updated_at)))::float8
      FROM jorb WHERE state IN ({IN_FLIGHT_STATES_SQL})
     GROUP BY queue, state
    UNION ALL
    SELECT 'live', queue, 'waiting', COUNT(*)::bigint, NULL::float8
      FROM jorb WHERE state = 'waiting'
     GROUP BY queue
    UNION ALL
    SELECT 'recent', queue, state::text, COUNT(*)::bigint, NULL::float8
      FROM jorb
     WHERE state IN ({TERMINAL_STATES_SQL})
       AND COALESCE(finished_at, updated_at) >= now() - $1::interval
     GROUP BY queue, state
    UNION ALL
    SELECT 'queue', name, NULL::text,
           (CASE WHEN paused THEN 1 ELSE 0 END)::bigint, NULL::float8
      FROM jorb_queue
    UNION ALL
    SELECT 'workers', NULL::text, NULL::text, COUNT(*)::bigint, NULL::float8
      FROM jorb_worker
     WHERE shutdown_at IS NULL
       AND last_seen_at > now() - make_interval(secs => $2)
"""

#: Registers a client's interest in one specific job and reports that job's
#: state in the same round trip.
#:
#: ORDER MATTERS, and it is the same argument the schema makes over
#: jorb_done_notify: demand (``awaited``) is set on the VERY ROW whose state
#: change would notify, so the two writers take the same row lock and
#: PostgreSQL orders them. Either the worker's terminal UPDATE sees
#: ``awaited`` and notifies us, or it committed first and the ``state`` this
#: statement returns is already terminal -- in which case the reply tells the
#: client so and no notification is owed. There is no third case, so a watch
#: can never hang waiting for an event that already happened.
#:
#: The UPDATE is conditional on ``NOT awaited`` so a re-watch is not a row
#: write; the CTE's outer read still answers from the pre-update snapshot,
#: where ``state`` is whatever it already was. NULL means no such job.
WATCH_JOB_SQL = """
    WITH registered AS (
        UPDATE jorb SET awaited = TRUE
         WHERE id = $1 AND NOT awaited
     RETURNING state::text AS state
    )
    SELECT COALESCE(
        (SELECT state FROM registered),
        (SELECT state::text FROM jorb WHERE id = $1)
    ) AS state
"""


#: The actions that write a job, and so take ``jobs.operate``: the same
#: verbs the admin API's operator routes are. ``watch_job`` sets
#: ``jorb.awaited``, which is demand registration, not an operator's act.
OPERATOR_ACTIONS: Final = frozenset({"cancel_job", "rerun_job", "set_priority"})


class InvalidMessage(ValueError):
    """A client message rejected by validation.

    ``str(exc)`` is the message sent back to the client, so it must be safe to
    show and must not embed unbounded client text.
    """


class Outbox(Protocol):
    """Where a client's events go: a socket's bridge, drained by its own loop."""

    def put(self, event: dict[str, Any]) -> None:
        """Queue ``event`` for the client. Any thread; never blocks."""


@dataclass(frozen=True, slots=True)
class BridgeOutbox:
    """A socket's outbox: the platform ``ChannelBridge`` its pump drains."""

    bridge: ChannelBridge
    channel: str = "jobs.live"

    def put(self, event: dict[str, Any]) -> None:
        self.bridge.deliver(Message(self.channel, event))


def _new_limit_id() -> str:
    """A connection's key on the action limiter: random, never reused."""
    return uuid.uuid4().hex


@dataclass(eq=False)
class ClientConnection:
    """One connected dashboard: who it is, what it asked for, its outbox.

    Hashed by identity (``eq=False``): it is a member of the subscription
    sets, and two connections are never the same one.
    """

    outbox: Outbox
    channels: set[str]
    connected_at: datetime
    #: This connection's own key on the feed's action limiter
    #: (:meth:`LiveFeed.is_rate_limited`): random, so no two connections --
    #: and no connection and a later one at the same address -- share counts.
    limit_id: str = field(default_factory=_new_limit_id)
    #: Actions the limiter would still admit in the current window, as of the
    #: last frame it counted (None until it has counted one).
    actions_remaining: int | None = None
    #: Who the upgrade guard admitted: a signed-in session, or the owner of
    #: the API key the handshake presented (None only where a test builds
    #: one). Replaced by who the handshake names NOW each time the feed asks
    #: again (:meth:`LiveFeed.reauthorize`).
    user: SessionUser | KeyPrincipal | None = None
    #: The handshake's headers (its session cookie or key): what the feed
    #: re-resolves the account from while the socket lives.
    headers: dict[str, str] = field(default_factory=dict)
    uid: int | None = None  # For multi-tenancy

    @property
    def may_operate(self) -> bool:
        """Whether this client's account may run the operator actions."""
        return self.user is not None and self.user.has_perm(OPERATE)

    @property
    def actor(self) -> Actor:
        """Who this client's operator actions are recorded as in the jobs'
        history: the signed-in account (a session), or the owner of the user
        API key the handshake presented (the feed reads no other key). Asked
        only of a client that may operate, so one with an account."""
        if self.user is None:
            raise PermissionError("an operator action needs an account")
        via = (
            ActorVia.SESSION if isinstance(self.user, SessionUser) else ActorVia.API_KEY
        )
        return Actor(id=self.user.id, via=via)


class LiveFeed:
    """The dashboard feed: subscriptions, watches, actions and the poll.

    Uses ONLY PostgreSQL LISTEN/NOTIFY - no Redis, no external dependencies:
    the feed listens directly to PostgreSQL through the platform's LISTEN hub.
    """

    def __init__(
        self,
        database: Database | None = None,
        *,
        max_subscriptions: int = 100,
        max_actions_per_second: int = 10,
        max_clients: int = MAX_CLIENTS,
        snapshot_interval_seconds: float = DEFAULT_SNAPSHOT_INTERVAL_SECONDS,
        snapshot_window_seconds: float = DEFAULT_SNAPSHOT_WINDOW_SECONDS,
        priority_ceiling: int = DEFAULT_PRIORITY_CEILING,
        liveness_grace_seconds: float = DEFAULT_LIVENESS_GRACE_SECONDS,
        reauthorize_interval_seconds: float = DEFAULT_REAUTHORIZE_INTERVAL_SECONDS,
        limiter: InMemoryRateLimitBackend | None = None,
    ):
        # The platform Database every query here runs on: handed in, or
        # bound by the front's startup (bind()) once its database is the
        # process default. The feed never closes it.
        self._database = database
        self.max_subscriptions = max_subscriptions
        self.max_actions_per_second = max_actions_per_second
        # Per-connection actions are counted on the platform's in-process
        # limiter (a connection lives in this process and nowhere else):
        # the monotonic clock, the RATELIMIT_MAX_BUCKETS cap, refusals in
        # hyperdjango_rate_limit_hits_total. A test hands in its own limiter
        # (one built with a clock that reads a constant holds the window
        # still). This feed's keys are its own: two feeds in one process
        # share the limiter, not their counts.
        self._limiter: InMemoryRateLimitBackend = (
            limiter if limiter is not None else in_process_limiter()
        )
        self._limit_namespace: str = uuid.uuid4().hex
        # The front-wide connection cap (see MAX_CLIENTS). Per-connection
        # limits say nothing about how many connections there are.
        self.max_clients = max_clients
        # The priority ceiling this deployment's workers run with (`hyper jobs worker
        # --priority-ceiling`). `set_priority` writes jorb.priority directly, so a
        # dashboard could otherwise push a job above every worker's ceiling
        # -- where it is never claimed, never fails and never reaches the
        # dead letters. Declared, not observed: the ceiling belongs to the worker
        # fleet and is invisible from here.
        self.priority_ceiling = priority_ceiling
        # Seconds without a heartbeat before this dashboard calls a worker
        # dead (`liveness_grace_seconds` in jobs.toml). It must match what
        # hyper jobs monitor sweeps with, because the monitor ACTS on that judgement
        # (requeueing the worker's jobs) while this only draws it.
        self.liveness_grace_seconds = liveness_grace_seconds
        if snapshot_interval_seconds <= 0:
            raise ValueError("snapshot_interval_seconds must be positive")
        self.snapshot_interval_seconds = snapshot_interval_seconds
        self.snapshot_window = timedelta(seconds=snapshot_window_seconds)
        if reauthorize_interval_seconds <= 0:
            raise ValueError("reauthorize_interval_seconds must be positive")
        self.reauthorize_interval_seconds = reauthorize_interval_seconds
        #: Who a socket's handshake names now (:func:`install_live_feed` binds
        #: the front's session and keys). None only for a feed a test drives
        #: directly, with no socket and no handshake to re-read.
        self.identity: HandshakeIdentity | None = None

        # Client management. Every socket's loop and the feed's own thread
        # read and change these, so every change is under the lock.
        self._lock = threading.Lock()
        self._next_client = 0
        self.clients: dict[int, ClientConnection] = {}
        # Places the upgrade guard granted whose sockets are not registered
        # yet (monotonic instants; see ADMISSION_HOLD_SECONDS).
        self._admitting: deque[float] = deque()
        self.subscriptions: dict[str, set[ClientConnection]] = {}

        # This feed's receivers on the process's LISTEN hub, one per channel
        # in LISTEN_CHANNELS while it is listening (see listen()).
        self._listens: list[Subscription] = []
        #: The install this feed's Database reaches (``db.install_of``), read
        #: by listen(): it forwards only notifications naming it, so a
        #: dashboard never shows another install's jobs.
        self.install = ""

        # The dashboard page, read from the package once and held.
        self._dashboard_html: str | None = None

        # In-flight notification broadcast tasks (kept to avoid GC of
        # fire-and-forget tasks; bounded so a flood cannot grow unbounded)
        self._notification_tasks: set[asyncio.Task] = set()
        self.max_pending_notifications = 1000

        # The feed's own thread (start/stop): the poll and the LISTEN
        # receivers run on its loop.
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        # Statistics. `snapshot_queries` is the feed's entire database cost,
        # counted where it is incurred: it must stay flat while nobody is
        # subscribed and must not scale with the number of subscribers, and
        # pyjobby_tests/test_ws_snapshot.py asserts exactly that.
        self.stats = {
            "total_connections": 0,
            "current_connections": 0,
            "messages_sent": 0,
            "messages_received": 0,
            "events_received": 0,
            "snapshot_queries": 0,
            "errors": 0,
            "authorization_ended": 0,
        }

    # =========================================================================
    # The database, the counters
    # =========================================================================

    @property
    def database(self) -> Database:
        """The Database every query runs on (handed in, or bound)."""
        if self._database is None:
            raise RuntimeError("LiveFeed has no database: bind() it first")
        return self._database

    def bind(self, database: Database) -> None:
        """Run on ``database`` (the front's, at its startup)."""
        self._database = database

    def count(self, name: str, n: int = 1) -> None:
        """Bump one counter (every thread the feed runs on bumps them)."""
        with self._lock:
            self.stats[name] += n

    # =========================================================================
    # LISTEN
    # =========================================================================

    async def listen(self) -> None:
        """Receive this feed's NOTIFY channels through the platform's LISTEN
        hub (``hyperdjango.listen``), delivered on the running loop.

        Every channel this feed LISTENs on is emitted by a trigger in
        hyperdjango/jobs/models.py JORB_NOTIFY -- LISTENing on a name nothing NOTIFYs
        is accepted by PostgreSQL and then waits forever, which is a promise
        to subscribers that cannot be kept (pyjobby_tests/test_ws_snapshot.py
        checks this set against the catalog). There is deliberately no
        per-transition channel here: the whole-system view is polled (see
        SNAPSHOT_SQL), and the only per-job push is jorb_done, which the
        schema gates on jorb.awaited -- so it fires only for jobs a
        watch_job actually asked about.

        The hub owns the LISTEN connection and re-establishes it itself after
        a drop, so there is no connection here to watch or reopen; whether it
        is up is ``/api/live``'s ``notify_connection``. Idempotent. All or
        nothing: a channel the hub refuses unsubscribes the ones before it.
        """
        if self._listens:
            return
        loop = asyncio.get_running_loop()
        self.install = await db.install_of(self.database)
        try:
            for channel in LISTEN_CHANNELS:
                self._listens.append(
                    subscribe(
                        self.database.url,
                        channel,
                        on_loop(loop, self._receiver(channel)),
                    )
                )
        except BaseException:
            self.unlisten()
            raise
        logger.info("PostgreSQL LISTEN subscriptions established")

    def unlisten(self) -> None:
        """End every LISTEN subscription this feed holds (idempotent)."""
        while self._listens:
            self._listens.pop().close()

    def notify_connection(self) -> bool:
        """Subscribed, and the platform listener connected and LISTENing on
        every channel this process wants on its current connection."""
        reading = listener_stats(self.database.url)
        return bool(self._listens) and reading is not None and reading.listening

    def _receiver(self, channel: str) -> Callable[[str], None]:
        """The hub receiver for ``channel``: one payload, on the loop."""

        def receive(payload: str) -> None:
            self.handle_notification(channel, payload)

        return receive

    def handle_notification(self, channel: str, payload: str) -> None:
        """Handle a PostgreSQL NOTIFY event, on the loop that listen() ran on
        (the hub hands each one over to it), never on the listener's thread.

        Scheduled as a task to avoid blocking. Task handles are kept in a
        bounded set so they cannot be garbage-collected mid-flight; if too
        many are pending, the notification is dropped (dashboard events are
        lossy by design).
        """
        if len(self._notification_tasks) >= self.max_pending_notifications:
            logger.warning(
                f"Too many pending notification tasks "
                f"({len(self._notification_tasks)}); dropping notification "
                f"on channel {channel}"
            )
            return

        task = asyncio.create_task(self.process_notification(channel, payload))
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)

    async def process_notification(self, channel: str, payload: str) -> None:
        """Process and broadcast a notification to the subscribed clients."""
        try:
            notice = db.parse_notice(payload)
            if notice is None:
                logger.error(
                    f"NOTIFY payload on {channel} is not the job engine's: {payload!r}"
                )
                self.count("errors")
                return
            # Another install's notification (every channel is database-wide)
            # is not this dashboard's to show.
            if notice["install"] != self.install:
                return
            data = {k: v for k, v in notice.items() if k != "install"}
            event = _event_frame(channel, data)
            self.broadcast_event(self.determine_broadcast_channel(channel, data), event)
            self.count("events_received")

        # blind-except: one notification that cannot be processed is counted and logged; the feed goes on with the next.
        except Exception as e:
            logger.error(f"Error processing notification: {e}")
            self.count("errors")

    def determine_broadcast_channel(self, event_type: str, data: dict[str, Any]) -> str:
        """Which feed channel a notification is broadcast on."""
        if event_type == db.CHANNEL_DONE:
            # Delivered only to the clients that asked for THIS job. The
            # notification exists at all only because one of them registered
            # demand on the row (see WATCH_JOB_SQL).
            return f"{JOB_CHANNEL_PREFIX}{data.get('id')}"

        elif event_type == db.CHANNEL_SCHEDULE_EXECUTED:
            return "schedules"

        return "jobs"

    # =========================================================================
    # The page, the counters' route
    # =========================================================================

    def dashboard_html(self) -> str:
        """The dashboard page, read from the package on first use and cached
        (through :data:`DASHBOARD_HTML`, so it works from a wheel, a
        zipimport or a source checkout alike)."""
        if self._dashboard_html is None:
            self._dashboard_html = DASHBOARD_HTML.read_text(encoding="utf-8")
        return self._dashboard_html

    def health(self) -> dict[str, Any]:
        """The feed's counters, its client count, the snapshot interval it
        polls at and whether its LISTEN is up: ``notify_connection`` is reported because a feed whose LISTEN
        connection died still accepts sockets while every watch_job waits
        for a jorb_done that cannot arrive."""
        with self._lock:
            stats = dict(self.stats)
            clients = len(self.clients)
        return {
            "status": "healthy",
            "stats": stats,
            "clients": clients,
            "max_clients": self.max_clients,
            "snapshot_interval_seconds": self.snapshot_interval_seconds,
            "notify_connection": self.notify_connection(),
            "timestamp": utc_now().isoformat(),
        }

    # =========================================================================
    # Connections
    # =========================================================================

    def at_capacity(self) -> bool:
        """Whether one more socket would pass :attr:`max_clients` (the
        connected ones and the places granted to sockets being accepted)."""
        with self._lock:
            self._lapse_admissions_locked(time.monotonic())
            return len(self.clients) + len(self._admitting) >= self.max_clients

    def admit(self) -> bool:
        """Take a place under :attr:`max_clients` for a socket about to be
        accepted, or answer False when there is none. Checked and taken
        under the lock, so concurrent handshakes cannot all see the last
        place; :meth:`connect` turns the place into the client."""
        now = time.monotonic()
        with self._lock:
            self._lapse_admissions_locked(now)
            if len(self.clients) + len(self._admitting) >= self.max_clients:
                return False
            self._admitting.append(now)
            return True

    def _lapse_admissions_locked(self, now: float) -> None:
        """Drop places whose socket never arrived (the caller holds the lock)."""
        while self._admitting and now - self._admitting[0] > ADMISSION_HOLD_SECONDS:
            self._admitting.popleft()

    def connect(
        self,
        outbox: Outbox,
        user: SessionUser | KeyPrincipal | None = None,
        headers: dict[str, str] | None = None,
    ) -> ClientConnection:
        """Register a client (its outbox, who it is and the handshake it
        came with) and greet it; it takes the place its admission held."""
        client = ClientConnection(
            outbox=outbox,
            channels=set(),
            connected_at=utc_now(),
            user=user,
            headers={} if headers is None else headers,
        )
        with self._lock:
            if self._admitting:
                self._admitting.popleft()
            self._next_client += 1
            self.clients[self._next_client] = client
            self.stats["total_connections"] += 1
            self.stats["current_connections"] += 1
        self.send_to_client(
            client,
            _event_frame(
                "connected",
                {
                    "server": "jobs-websocket",
                    "version": "1.0.0",
                    "backend": "PostgreSQL LISTEN/NOTIFY",
                },
            ),
        )
        return client

    def disconnect(self, client: ClientConnection) -> None:
        """Forget a client and every channel it held. Channel names are
        attacker-chosen, so a channel's last subscriber takes the dict KEY
        with it (see detach)."""
        with self._lock:
            for key, held in list(self.clients.items()):
                if held is client:
                    del self.clients[key]
                    self.stats["current_connections"] -= 1
            for channel in list(client.channels):
                self._detach_locked(client, channel)
            for channel, subscribers in list(self.subscriptions.items()):
                subscribers.discard(client)
                if not subscribers:
                    del self.subscriptions[channel]
        self._limiter.reset(self._limit_key(client))

    async def serve(self, ws: ZigWebSocket | WebSocket) -> None:
        """One dashboard socket, from accept to close: the ``/ws`` handler.

        The upgrade guard has already admitted it (session, permission,
        capacity) and named the account as ``ws.user``. Two cooperative
        tasks on the socket's own loop: the reader hands each frame to
        :meth:`handle_text_frame`; the writer sends whatever reaches the
        client's outbox. Whichever ends first ends both, and the client is
        forgotten however the socket ends.
        """
        await ws.accept()
        async with ChannelBridge(
            max_queue=MAX_PENDING_EVENTS, overflow=Overflow.DROP_OLDEST
        ) as bridge:
            client = self.connect(BridgeOutbox(bridge), ws.user, dict(ws.headers))
            logger.info(
                f"WebSocket connected: {ws.client_ip} "
                f"(total: {self.stats['current_connections']})"
            )

            async def write() -> None:
                while (msg := await bridge.get()) is not None:
                    await ws.send_json(msg.data)

            async def read() -> None:
                while True:
                    frame = await ws.receive()
                    # Only TEXT frames are messages: a binary frame draws no
                    # reply and is not counted.
                    if isinstance(frame, bytes):
                        continue
                    self.count("messages_received")
                    await self.handle_text_frame(client, frame)

            async def recheck() -> None:
                # The account is asked again on every interval: one whose
                # session ended, whose key was revoked or expired, or who
                # lost jobs.view stops receiving the feed.
                while True:
                    await asyncio.sleep(self.reauthorize_interval_seconds)
                    if not await self.reauthorize(client, VIEW):
                        self.count("authorization_ended")
                        logger.info(
                            f"WebSocket closed: its account may no longer "
                            f"read the feed ({ws.client_ip})"
                        )
                        await ws.close(CLOSE_AUTHORIZATION_ENDED, "Authorization ended")
                        return

            reader = asyncio.create_task(read())
            writer = asyncio.create_task(write())
            checker = asyncio.create_task(recheck())
            try:
                done, _ = await asyncio.wait(
                    (reader, writer, checker), return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    error = task.exception()
                    if error is not None and not isinstance(
                        error, WebSocketDisconnect | OSError
                    ):
                        logger.error(f"WebSocket error: {error}")
                        self.count("errors")
            finally:
                for task in (reader, writer, checker):
                    task.cancel()
                await asyncio.gather(reader, writer, checker, return_exceptions=True)
                self.disconnect(client)
                logger.info(
                    f"WebSocket disconnected "
                    f"(remaining: {self.stats['current_connections']})"
                )

    async def reauthorize(self, client: ClientConnection, permission: str) -> bool:
        """Whether ``client``'s account holds ``permission`` NOW: who its
        handshake names is resolved again (a session as every HTTP request
        resolves it, a key through the front's key check) and held on the
        client. A feed with no identity bound (driven directly by a test,
        no handshake) judges the account it was given."""
        if self.identity is not None:
            client.user = await self.identity.principal(client.headers, "/ws")
        return client.user is not None and client.user.has_perm(permission)

    # =========================================================================
    # Frames and actions
    # =========================================================================

    def _limit_key(self, client: ClientConnection) -> str:
        return injective_join([self._limit_namespace, client.limit_id])

    def is_rate_limited(self, client: ClientConnection) -> bool:
        """Charge one action to the client on the platform limiter:
        ``max_actions_per_second`` per one-second window.

        Returns True (and charges nothing) when the window is already full.
        """
        admission = admit_in_process(
            self._limiter, self._limit_key(client), self.max_actions_per_second, 1
        )
        client.actions_remaining = admission.remaining
        return not admission.allowed

    async def handle_text_frame(self, client: ClientConnection, raw: str) -> None:
        """Meter, size-check, parse and dispatch one inbound TEXT frame.

        Metering happens FIRST, before parsing and before the action lookup:
        every frame costs one token, so a flood of invalid JSON or unknown
        actions is limited exactly like a flood of valid requests.
        """
        if self.is_rate_limited(client):
            self.send_error(client, "Rate limit exceeded")
            return

        if len(raw) > MAX_MESSAGE_LENGTH:
            self.send_error(
                client, f"Message too large (max {MAX_MESSAGE_LENGTH} characters)"
            )
            return

        try:
            data = fast_json_loads(raw)
        except ValueError:
            self.send_error(client, "Invalid JSON")
            return

        # `"a bare string"`, `123`, `[]` and `null` are all valid JSON and
        # none of them is a message. Refused by SHAPE here, so the dispatcher
        # can assume a mapping.
        if not isinstance(data, dict):
            self.send_error(client, "Message must be a JSON object")
            return

        try:
            await self.handle_message(client, data)
        # blind-except: a handler failure is reported to the client as an opaque error and to the log with its detail; the socket stays open.
        except Exception as e:
            # The DETAIL goes to the log, never to the frame: an unhandled
            # exception here is usually the driver's, and a driver error
            # quotes the failing SQL, the relation and the column.
            logger.error(f"Error handling message: {type(e).__name__}: {e}")
            self.send_error(client, INTERNAL_ERROR_MESSAGE)
            self.count("errors")

    @staticmethod
    def validate_channels(channels: Any) -> list[str]:
        """Validate a subscribe/unsubscribe channel list."""
        if not isinstance(channels, list):
            raise InvalidMessage("channels must be an array")
        for channel in channels:
            if not isinstance(channel, str):
                raise InvalidMessage("channel names must be strings")
            if len(channel) > MAX_CHANNEL_NAME_LENGTH:
                raise InvalidMessage(
                    f"Channel name too long (max {MAX_CHANNEL_NAME_LENGTH} characters)"
                )
        return channels

    @staticmethod
    def validate_job_id(job_id: Any) -> int:
        """Validate a job id: a non-negative integer inside ``jorb.id``'s range.

        Nothing else may reach the database. A driver may silently *truncate*
        a float bound to a bigint parameter, so an unvalidated ``job_id`` of
        ``N + 0.9`` would act on job N while the reply echoed ``N + 0.9``.
        Booleans are rejected explicitly (``bool`` is an ``int`` subclass), and
        absence is an explicit ``None`` check so that ``job_id: 0`` is reported
        as a missing job rather than as a missing field.
        """
        if job_id is None:
            raise InvalidMessage("Missing job_id")
        if isinstance(job_id, bool) or not isinstance(job_id, int):
            raise InvalidMessage("job_id must be an integer")
        value: int = job_id
        if not 0 <= value <= JOB_ID_CEILING:
            raise InvalidMessage(f"job_id must be between 0 and {JOB_ID_CEILING}")
        return value

    def validate_priority(self, priority: Any) -> int:
        """Validate a priority: an int32 (the width of the jorb.priority column)
        at or below this deployment's worker priority ceiling.

        The column's width is not the real bound. `jorb_claim()` takes only
        jobs whose `priority <= the claiming worker's ceiling`, so an operator
        who raises a job above it has not deprioritized it -- they have made
        it unclaimable, permanently, with no error, no retry and no dead letter
        entry. The predicate is the client's, imported, so the two doors onto
        the same column cannot drift apart.
        """
        if priority is None:
            raise InvalidMessage("Missing priority")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise InvalidMessage("priority must be an integer")
        value: int = priority
        if not INT4_MIN <= value <= INT4_MAX:
            raise InvalidMessage(f"priority must be between {INT4_MIN} and {INT4_MAX}")
        try:
            validate_priority(value, self.priority_ceiling)
        except ValueError:
            raise InvalidMessage(
                f"priority {value} is above the worker priority ceiling "
                f"({self.priority_ceiling}): the job would sit 'queued' forever, "
                f"unclaimable. LOWER is MORE urgent, so least-urgent work "
                f"wants a value just under {self.priority_ceiling}."
            ) from None
        return value

    def validate_message(self, action: Any, data: dict[str, Any]) -> None:
        """Validate and normalize one message in place, before dispatch.

        All per-action input validation lives here rather than in the
        handlers, so an action added to the dispatcher inherits the bounds by
        naming its parameters here — and no handler can forget a check.
        """
        if action in ("subscribe", "unsubscribe"):
            data["channels"] = LiveFeed.validate_channels(data.get("channels", []))
        if action in (
            "cancel_job",
            "rerun_job",
            "set_priority",
            "watch_job",
            "unwatch_job",
        ):
            data["job_id"] = LiveFeed.validate_job_id(data.get("job_id"))
        if action == "set_priority":
            data["priority"] = self.validate_priority(data.get("priority"))

    async def handle_message(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Authorize, validate and dispatch one decoded client message.

        Rate limiting happens upstream in :meth:`handle_text_frame`: by the
        time a message gets here it has already been metered.
        """
        action = data.get("type")

        if not action:
            self.send_error(client, "Missing 'type' field")
            return

        # `isinstance` before the lookup: `action` is whatever the client's
        # JSON said, and an unhashable one (a list, an object) would raise
        # TypeError out of the dict lookup.
        handler_name = ACTIONS.get(action) if isinstance(action, str) else None
        if handler_name is None:
            self.send_error(client, f"Unknown frame type: {action}")
            return

        # The operator verbs are the admin API's actions over a socket, and
        # take the same permission; every other action is a reader's. Asked
        # of the account the handshake names NOW (reauthorize), so a session
        # ended or a key revoked while the socket was open acts no more.
        # Asked before validation, so a viewer's write is refused for what it
        # is, whatever its arguments.
        needed = OPERATE if action in OPERATOR_ACTIONS else VIEW
        if not await self.reauthorize(client, needed):
            self.send_error(client, f"Permission denied: {action} requires {needed}")
            return

        try:
            self.validate_message(action, data)
        except InvalidMessage as e:
            self.send_error(client, str(e))
            return

        # Looked up on `self`, so a subclass override (or a test's) is what
        # runs -- binding the function objects in ACTIONS itself would pin
        # dispatch to this class forever.
        # dynamic-attr: the ACTIONS table names methods, resolved on the instance so an override takes effect (see above)
        handler: ActionHandler = getattr(self, handler_name)
        await handler(client, data)

    async def handle_subscribe(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Channel subscription (channels validated by validate_message: a
        list of strings, each length-bounded)."""
        channels = data.get("channels", [])

        if len(client.channels) + len(channels) > self.max_subscriptions:
            self.send_error(
                client, f"Max subscriptions exceeded ({self.max_subscriptions})"
            )
            return

        for channel in channels:
            self.attach(client, channel)

        self.send_to_client(
            client,
            _event_frame("subscribed", {"channels": list(client.channels)}),
        )

        logger.debug(f"Client subscribed to: {channels}")

    async def handle_unsubscribe(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Channel unsubscription (channels validated by validate_message)."""
        channels = data.get("channels", [])

        for channel in channels:
            self.detach(client, channel)

        self.send_to_client(
            client,
            _event_frame("unsubscribed", {"channels": channels}),
        )

    def attach(self, client: ClientConnection, channel: str) -> None:
        """Record that `client` wants `channel`. The one place demand is
        registered, so every feed reads it the same way."""
        with self._lock:
            if channel not in client.channels:
                client.channels.add(channel)
                self.subscriptions.setdefault(channel, set()).add(client)

    def detach(self, client: ClientConnection, channel: str) -> None:
        """Withdraw `client`'s interest in `channel`.

        Channel names are attacker-chosen, so the last subscriber must take
        the dict KEY with it: an empty set left behind is unbounded,
        attacker-controlled memory. Every removal path goes through here.
        """
        with self._lock:
            self._detach_locked(client, channel)

    def _detach_locked(self, client: ClientConnection, channel: str) -> None:
        client.channels.discard(channel)
        subscribers = self.subscriptions.get(channel)
        if subscribers is not None:
            subscribers.discard(client)
            if not subscribers:
                del self.subscriptions[channel]

    async def handle_watch_job(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Follow ONE job to its terminal state (job_id validated upstream).

        This is the per-job primitive that replaced tailing every transition.
        It is bounded by what the client asked for -- one job, one row of
        demand, one notification.

        Registering the watch sets `jorb.awaited`, which is precisely the gate
        `jorb_done_notify` tests, so the notification exists only because
        somebody is watching. The reply carries the job's CURRENT state, which
        is what makes the watch race-free: see WATCH_JOB_SQL.
        """
        job_id = data["job_id"]
        channel = f"{JOB_CHANNEL_PREFIX}{job_id}"

        if channel not in client.channels and (
            len(client.channels) >= self.max_subscriptions
        ):
            self.send_error(
                client, f"Max subscriptions exceeded ({self.max_subscriptions})"
            )
            return

        try:
            state = await self.database.query_val(WATCH_JOB_SQL, job_id)
        # blind-except: a failed watch is reported to the client as an opaque error and to the log with its detail.
        except Exception as e:
            logger.error(f"Error watching job {job_id}: {type(e).__name__}: {e}")
            self.send_error(client, f"Failed to watch job. {INTERNAL_ERROR_MESSAGE}")
            self.count("errors")
            return

        if state is None:
            self.send_error(client, f"Job {job_id} not found")
            return

        self.attach(client, channel)
        self.send_to_client(
            client,
            _event_frame(
                "watching", {"job_id": job_id, "channel": channel, "state": state}
            ),
        )

    async def handle_unwatch_job(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Stop following one job (job_id validated upstream).

        `jorb.awaited` is deliberately NOT cleared. It is a latch, exactly as
        it is for JobClient.wait_for_result: clearing it would race a terminal
        UPDATE that has already read the row and decided to notify, and the
        cost of leaving it set is one extra notification for one job that is
        about to finish anyway.
        """
        job_id = data["job_id"]
        channel = f"{JOB_CHANNEL_PREFIX}{job_id}"
        self.detach(client, channel)
        self.send_to_client(
            client,
            _event_frame("unwatched", {"job_id": job_id, "channel": channel}),
        )

    async def handle_cancel_job(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Job cancellation (operator; job_id validated by validate_message)."""
        job_id = data["job_id"]

        try:
            # shared cancel path: immediate for queued/waiting, delivered
            # to the executing worker for claimed/running
            # the operator verb (operating.cancel_job): its outcome is the
            # event payload, so this surface says what the admin API says
            outcome = await cancel_job(self.database, job_id, actor=client.actor)
            self.send_to_client(
                client,
                _event_frame("job_cancelled", outcome.to_json()),
            )
            logger.info(f"Job {job_id} cancel outcome: {outcome.state.value}")
        except (JobNotFound, OperatingRefused) as refused:
            self.send_error(client, str(refused))

        # blind-except: a failed cancel is reported to the client as an opaque error and to the log with its detail.
        except Exception as e:
            logger.error(f"Error cancelling job {job_id}: {type(e).__name__}: {e}")
            self.send_error(client, f"Failed to cancel job. {INTERNAL_ERROR_MESSAGE}")
            self.count("errors")

    async def handle_rerun_job(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """A job RE-RUN (operator; job_id validated by validate_message).

        Named for what it does: this surface deliberately allows re-running
        FINISHED jobs (db.rerun_job), which repeats their side effects. The
        admin API and CLI `retry` verbs refuse finished jobs, so the two
        words must stay distinct.
        """
        job_id = data["job_id"]

        try:
            # shared re-run verb -- jobs keep their ids across reruns. fresh
            # is stated, not defaulted, and echoed in the event: "restart
            # from step 1" vs "resume from checkpoints" are opposite answers
            # to the same button, so the payload must say which happened.
            outcome = await rerun_job(
                self.database, job_id, fresh=True, actor=client.actor
            )
            self.send_to_client(
                client,
                _event_frame("job_rerun", outcome.to_json()),
            )
            logger.info(f"Job {job_id} requeued via WebSocket")
        except (JobNotFound, OperatingRefused) as refused:
            self.send_error(client, str(refused))

        # blind-except: a failed rerun is reported to the client as an opaque error and to the log with its detail.
        except Exception as e:
            logger.error(f"Error rerunning job {job_id}: {type(e).__name__}: {e}")
            self.send_error(client, f"Failed to rerun job. {INTERNAL_ERROR_MESSAGE}")
            self.count("errors")

    async def handle_set_priority(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Priority adjustment (operator; job_id and priority validated
        by validate_message, the priority against this deployment's
        ceiling)."""
        job_id = data["job_id"]
        priority = data["priority"]

        try:
            # the operator verb (operating.set_priority, over the shared
            # db.UPDATE_PRIORITY_SQL state guard): its outcome is the event
            # payload and its refusal the error, as for cancel and rerun
            outcome = await set_priority(
                self.database, job_id, priority, actor=client.actor
            )
            self.send_to_client(
                client,
                _event_frame("priority_set", outcome.to_json()),
            )
            logger.info(f"Job {job_id} priority adjusted to {priority} via WebSocket")
        except (JobNotFound, OperatingRefused) as refused:
            self.send_error(client, str(refused))
        # blind-except: a failed priority change is reported to the client as an opaque error and to the log with its detail.
        except Exception as e:
            logger.error(
                f"Error adjusting priority of job {job_id}: {type(e).__name__}: {e}"
            )
            self.send_error(
                client, f"Failed to adjust priority. {INTERNAL_ERROR_MESSAGE}"
            )
            self.count("errors")

    async def get_queue_controls(self) -> dict[str, dict[str, Any]]:
        """Fetch jorb_queue control rows keyed by queue name.

        The statement is :data:`db.QUEUE_CONTROLS_SQL`, shared with
        ``AdminAPI.list_queue_controls`` -- see that constant for why the
        sharing goes through ``db`` rather than through the admin API.
        """
        rows = await self.database.query(db.QUEUE_CONTROLS_SQL)
        return {
            r["name"]: {
                "paused": r["paused"],
                "max_active_jobs": r["max_active_jobs"],
                "rate_limit": r["rate_limit"],
            }
            for r in rows
        }

    async def get_live_worker_count(
        self, stale_after_seconds: float | None = None
    ) -> int:
        """Count live workers in the registry (no shutdown, fresh heartbeat).

        ``None`` means this feed's configured threshold, not a platform
        constant: the dashboard has to call a worker dead at the same moment
        hyper jobs monitor does, and only the deployment knows when that is.
        """
        count: int = await self.database.query_val(
            """
            SELECT COUNT(*) FROM jorb_worker
            WHERE shutdown_at IS NULL
              AND last_seen_at > now() - make_interval(secs => $1)
            """,
            self.liveness_grace_seconds
            if stale_after_seconds is None
            else stale_after_seconds,
        )
        return count

    async def handle_get_stats(
        self, client: ClientConnection, data: dict[str, Any]
    ) -> None:
        """Stats request."""
        queues = await self.get_queue_controls()
        workers_live = await self.get_live_worker_count()
        with self._lock:
            server = dict(self.stats)

        self.send_to_client(
            client,
            _event_frame(
                "stats",
                {
                    "server": server,
                    "queues": queues,
                    "workers_live": workers_live,
                    "client": {
                        "connected_at": client.connected_at.isoformat(),
                        "channels": list(client.channels),
                        "actions_remaining": client.actions_remaining,
                    },
                },
            ),
        )

    # =========================================================================
    # Delivery
    # =========================================================================

    def broadcast_event(self, channel: str, event: dict[str, Any]) -> None:
        """Deliver ``event`` to every subscriber of ``channel``.

        Over a SNAPSHOT of the subscribers, taken under the lock: a client
        connecting, subscribing or leaving on another thread while the fan-out
        runs must not abandon it partway. Delivery is an outbox put, which
        never blocks and never raises, so one slow or gone client cannot hold
        up or break the fan-out to the rest.
        """
        with self._lock:
            subscribers = list(self.subscriptions.get(channel, ()))
        for client in subscribers:
            self.send_to_client(client, event)

    def send_to_client(self, client: ClientConnection, event: dict[str, Any]) -> None:
        """Queue ``event`` for one client (its socket's loop sends it)."""
        client.outbox.put(event)
        self.count("messages_sent")

    def send_error(self, client: ClientConnection, message: str) -> None:
        """Send an error to the client, bounding what is echoed back.

        Error text quotes client-supplied values (an unknown action name, a
        driver message), so every error is truncated to
        MAX_ERROR_MESSAGE_LENGTH characters: a large frame must never buy a
        larger reply.
        """
        if len(message) > MAX_ERROR_MESSAGE_LENGTH:
            message = message[: MAX_ERROR_MESSAGE_LENGTH - 1] + "…"
        self.send_to_client(client, error_frame(message))

    # =========================================================================
    # The aggregate snapshot
    # =========================================================================

    @staticmethod
    def empty_queue_stats() -> dict[str, Any]:
        """The zero row of the snapshot: every counter a queue can report.

        Materialised for every queue that appears at all, so a consumer never
        has to distinguish "absent" from "zero" -- a queue that just drained
        must read as 0, not vanish.
        """
        return {
            "queued": 0,
            "claimed": 0,
            "running": 0,
            "waiting": 0,
            "backlog_depth": 0,
            "scheduled": 0,
            "backlog_oldest_age_seconds": 0.0,
            "inflight_oldest_age_seconds": 0.0,
            "finished": 0,
            "dead_lettered": 0,
            "cancelled": 0,
            "skipped": 0,
            "paused": False,
        }

    def snapshot_demand(self) -> bool:
        """Is anybody subscribed to something a snapshot would feed?

        The gate on the poll loop, and the same principle the schema's NOTIFY
        gates use: no registered demand, no work. `subscriptions` drops a
        channel's key with its last subscriber (see detach), so a present key
        IS a live subscriber.
        """
        with self._lock:
            channels = list(self.subscriptions)
        return SNAPSHOT_CHANNEL in channels or any(
            channel.startswith(QUEUE_CHANNEL_PREFIX) for channel in channels
        )

    async def collect_snapshot(self) -> dict[str, Any]:
        """The aggregate a dashboard actually renders, in ONE query.

        One query for ALL subscribers, not one per subscriber: the database
        cost of the dashboard feed is a constant per interval, independent of
        how many browsers are open and independent of how many jobs per
        second the platform is running.
        """
        rows = await self.database.query(
            SNAPSHOT_SQL, self.snapshot_window, self.liveness_grace_seconds
        )
        self.count("snapshot_queries")

        queues: dict[str, dict[str, Any]] = {}
        workers_live = 0

        def bucket(name: str) -> dict[str, Any]:
            return queues.setdefault(name, LiveFeed.empty_queue_stats())

        for row in rows:
            kind, queue, state = row["kind"], row["queue"], row["state"]
            count, age = row["n"], row["age"]
            if kind == "workers":
                workers_live = count
                continue
            stats = bucket(queue)
            if kind == "queue":
                stats["paused"] = bool(count)
            elif kind == "backlog":
                # `queued` means CLAIMABLE NOW on every surface -- see
                # db.QUEUE_STATS_SQL, which this snapshot answers to. It is
                # the same number `backlog_depth` carries; both names are emitted
                # because the dashboard renders backlog-with-age while the
                # rest of the platform speaks in states.
                stats["backlog_depth"] = count
                stats["queued"] = count
                stats["backlog_oldest_age_seconds"] = max(float(age or 0.0), 0.0)
            elif kind == "scheduled":
                # Queued in the database, but deliberately not due yet. NOT
                # added to `queued`: a job scheduled for next week is not the
                # fleet falling behind.
                stats["scheduled"] = count
            elif kind == "inflight":
                stats[state] = count
                stats["inflight_oldest_age_seconds"] = max(
                    stats["inflight_oldest_age_seconds"], float(age or 0.0)
                )
            else:  # 'live' and 'recent' are plain per-state counts
                stats[state] = count

        for stats in queues.values():
            stats["workers_live"] = workers_live

        totals = LiveFeed.empty_queue_stats()
        del totals["paused"]
        for stats in queues.values():
            for key, value in stats.items():
                if key.endswith("_oldest_age_seconds"):
                    totals[key] = max(totals[key], value)
                elif key in totals:
                    totals[key] += value

        return {
            "snapshot_interval_seconds": self.snapshot_interval_seconds,
            "window_seconds": self.snapshot_window.total_seconds(),
            "workers_live": workers_live,
            "totals": totals,
            "queues": queues,
        }

    def broadcast_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Fan one snapshot out to everything that asked for part of it."""
        timestamp = frame_time(utc_now())
        self.broadcast_event(
            SNAPSHOT_CHANNEL,
            _event_frame("dashboard", snapshot, timestamp=timestamp),
        )
        for queue, stats in snapshot["queues"].items():
            self.broadcast_event(
                f"{QUEUE_CHANNEL_PREFIX}{queue}",
                _event_frame(
                    "queue_stats", {"queue": queue, **stats}, timestamp=timestamp
                ),
            )

    async def _rearm_job_watches(self) -> None:
        """Re-arm jorb.awaited for every actively-watched job, and push a
        completion for any already terminal.

        Bounded by the number of active watches, not by the job table. Runs
        WATCH_JOB_SQL per watched job — the same statement handle_watch_job
        uses — which sets awaited (idempotent: `AND NOT awaited`) and returns
        the current state in one round trip. A terminal state means either
        the job finished this interval or its NOTIFY was missed while the
        latch was clear; either way we deliver the jorb_done event the watch
        promised and drop the watch. A vanished row (state None) is also a
        terminal outcome for the watch.
        """
        # Parse defensively: `watch_job` only ever mints `job:<int>`, but a
        # client can `subscribe` to any string, and this loop runs for EVERY
        # connected client. An unparseable name must not stop snapshots and
        # watch re-arming for everybody.
        with self._lock:
            channels = list(self.subscriptions)
        watched: list[tuple[str, int]] = []
        for channel in channels:
            if not channel.startswith(JOB_CHANNEL_PREFIX):
                continue
            suffix = channel[len(JOB_CHANNEL_PREFIX) :]
            if not (suffix.isascii() and suffix.isdigit()):
                continue
            job_id = int(suffix)
            if job_id > JOB_ID_CEILING:
                continue
            watched.append((channel, job_id))
        for channel, job_id in watched:
            try:
                state = await self.database.query_val(WATCH_JOB_SQL, job_id)
            # blind-except: one watch that cannot be re-armed is logged; the others are re-armed.
            except Exception as e:
                logger.error(f"Error re-arming watch on job {job_id}: {e}")
                continue
            if state is not None and state not in TERMINAL_STATES:
                continue
            # terminal (or gone): deliver the completion the watch promised,
            # exactly as a live jorb_done NOTIFY would, then close the watch
            self.broadcast_event(
                channel,
                _event_frame("jorb_done", {"id": job_id, "state": state}),
            )
            with self._lock:
                for client in list(self.subscriptions.get(channel, ())):
                    self._detach_locked(client, channel)

    async def snapshot_tick(self) -> None:
        """One beat of the poll: re-arm the job watches, then -- only if
        somebody asked for aggregates -- one snapshot for all of them.

        The watches come BEFORE the demand gate (a job watch is its own
        demand). jorb.awaited is a latch a long-lived job's compact() clears
        to shed notification cost; a push-only watch has no fallback poll of
        its own, so without this a dashboard watching a machine that compacts
        would never learn it ended.
        """
        await self._rearm_job_watches()
        if not self.snapshot_demand():
            return
        self.broadcast_snapshot(await self.collect_snapshot())

    async def snapshot_broadcast(self) -> None:
        """Poll aggregates on an interval and push them to subscribers, until
        the feed is stopped.

        This loop IS the replacement for the deleted job_state_change
        firehose. Two properties make it affordable where the firehose was
        not, and both are asserted in pyjobby_tests/test_ws_snapshot.py:

        * it does nothing at all when nobody is subscribed, and
        * it issues one query per interval however many clients are attached.
        """
        while not self._stop.is_set():
            try:
                await asyncio.sleep(self.snapshot_interval_seconds)
                if self._stop.is_set():
                    break
                await self.snapshot_tick()
            except asyncio.CancelledError:
                break
            # blind-except: one failed beat is counted and logged; the poll goes on at the next interval.
            except Exception as e:
                logger.error(f"Error in snapshot broadcast: {e}")
                self.count("errors")

    # =========================================================================
    # The feed's own thread
    # =========================================================================

    def start(self) -> None:
        """Run the LISTEN receivers and the poll on a platform thread of the
        feed's own (the front's startup). Idempotent."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = platform_thread(self._main, name="jobs-live-feed")
        self._thread.start()

    def stop(self) -> None:
        """End the poll and the LISTEN subscriptions, and wait for the
        thread (the front's shutdown): it notices within one interval."""
        thread = self._thread
        if thread is None:
            return
        self._stop.set()
        thread.join(timeout=max(5.0, self.snapshot_interval_seconds * 3))
        self._thread = None

    def is_running(self) -> bool:
        """Started and its thread alive."""
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _main(self) -> None:
        loop = asyncio.new_event_loop()
        isolate_default_executor(loop, "jobs-live-feed-offload")
        try:
            loop.run_until_complete(self._run())
        finally:
            loop.close()

    async def _run(self) -> None:
        await self.listen()
        try:
            await self.snapshot_broadcast()
        finally:
            # The LISTEN receivers first, so no new notification fan-out is
            # started while the ones in flight are drained below.
            self.unlisten()
            for task in self._notification_tasks:
                task.cancel()
            await asyncio.gather(*self._notification_tasks, return_exceptions=True)


def _event_frame(
    kind: str, data: JSONValue, timestamp: str | None = None
) -> dict[str, JSONValue]:
    """One feed frame: the platform's envelope (:func:`ws_frame`) —
    ``{"type": kind, "timestamp": <ISO 8601>, "data": ...}``. ``timestamp``
    is given when one instant stamps several frames (a snapshot's fan-out)."""
    return ws_frame(
        kind,
        timestamp=frame_time(utc_now()) if timestamp is None else timestamp,
        data=data,
    )


#: The shape every ``/ws`` action handler has, once bound to a feed.
ActionHandler = Callable[[ClientConnection, dict[str, Any]], Awaitable[None]]

#: EVERY action ``/ws`` accepts, mapped to the method that serves it.
#:
#: :meth:`LiveFeed.handle_message` dispatches out of this table, so it IS the
#: protocol rather than a list beside it that can rot. The dashboard ships
#: with the front and is served by it: ``hyperdjango/jobs/static/live-dashboard.html``
#: sends these names, and a rename here without a rename there is a button
#: that silently does nothing -- which is why
#: pyjobby_tests/test_live_feed.py checks every frame ``type:`` the page
#: sends against these keys. A client frame names its action in ``type``,
#: the platform's frame key (:func:`hyperdjango.channels.ws_frame`).
#:
#: Method NAMES, resolved on the instance at dispatch time, so overriding a
#: handler on a subclass or a test double actually takes effect.
ACTIONS: Final[frozendict[str, str]] = frozendict(
    {
        "subscribe": "handle_subscribe",
        "unsubscribe": "handle_unsubscribe",
        "watch_job": "handle_watch_job",
        "unwatch_job": "handle_unwatch_job",
        "cancel_job": "handle_cancel_job",
        "rerun_job": "handle_rerun_job",
        "set_priority": "handle_set_priority",
        "get_stats": "handle_get_stats",
    }
)


# =============================================================================
# On the front
# =============================================================================


def upgrade_guard(
    feed: LiveFeed, auth: SessionAuth, keys: tuple[UserAPIKeyAuth, ...] = ()
) -> WebSocketUpgradeGuard:
    """The ``/ws`` admission, decided before the 101: the platform's
    session and RBAC -- anonymous 401, no ``jobs.view`` 403 -- then, for an
    admitted account, a place under the front's cap, taken under the feed's
    lock (:meth:`LiveFeed.admit`): a front at capacity is a 503 (an answer
    the client can act on). With no
    session, a platform API key the handshake presents (``Authorization:
    Bearer`` or ``X-API-Key``, read by ``keys`` -- the front's
    ``hyperdjango.jobs.keys``) is its owner: a refused key is the 401, a key
    whose owner may not read the 403."""
    platform = websocket_upgrade_guard(
        auth, Require.authenticated(), Require.permission(VIEW), identities=keys
    )

    def admit(
        path: str,
        query_string: str,
        headers: dict[str, str],
        path_params: dict[str, str | int | float | bool],
    ) -> int | UpgradeAdmission | None:
        decided = platform(path, query_string, headers, path_params)
        if not isinstance(decided, UpgradeAdmission):
            return decided
        # The place is taken only for an admitted account, under the feed's
        # lock, so concurrent handshakes cannot all take the last one.
        if not feed.admit():
            logger.warning(
                f"WebSocket refused: at capacity "
                f"({len(feed.clients)}/{feed.max_clients})"
            )
            feed.count("errors")
            return 503
        return decided

    return admit


def install_live_feed(
    app: HyperApp,
    auth: SessionAuth,
    feed: LiveFeed,
    *,
    keys: tuple[UserAPIKeyAuth, ...] = (),
    dashboard_path: str = LIVE_DASHBOARD_PATH,
) -> None:
    """Put the dashboard page (at ``dashboard_path``: ``/live`` on the
    front, ``/`` on the standalone feed server), the ``/ws`` feed and its
    counters on ``app``; the feed binds to the front's database and starts
    with the front, and stops with it. ``keys`` are the API-key identity
    establishers the feed's upgrade admits a key through."""
    page = (
        Require.authenticated(redirect_url="/auth/login"),
        Require.permission(VIEW),
    )

    @app.get(dashboard_path)
    @guard(*page)
    async def dashboard(request: Request) -> Response:
        """The live dashboard. It derives its websocket URL from its own
        location, so being served from here is the whole configuration."""
        return Response.html(feed.dashboard_html())

    @app.get("/api/live")
    @guard(Require.authenticated(), Require.permission(VIEW))
    async def live_health(request: Request) -> Response:
        return Response.json(feed.health())

    feed.identity = HandshakeIdentity(auth, keys)
    app.websocket("/ws", guard=upgrade_guard(feed, auth, keys))(feed.serve)
