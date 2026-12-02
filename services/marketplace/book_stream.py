"""An organization's market-watch stream (OB3c): server-sent events, resumable.

``GET /api/v1/market-watches/stream`` — ONE stream per organization carrying
every notice of its watches on the ``sse`` channel (``book.watch``, and its
own orders' ``book.own_order`` for an ``own_order`` watch), each as the
webhook would carry it.

**The ledger is the truth; NOTIFY is only a wake.** A notice is a
:class:`~services.marketplace.models.WatchNotice` row written in the book
step's transaction, with a ``NOTIFY`` that PostgreSQL delivers only at its
COMMIT (:func:`~services.marketplace.book_watch.deliver`). Every process
LISTENs once (:func:`install_watch_streams`) and wakes the streams it serves
for that organization; a stream then reads the ledger after its position. A
wake that is lost (the listener reconnecting) costs at most one heartbeat:
every heartbeat reads the ledger too.

**Resume.** Each event's id is its ledger position: the organization's own
sequence, given out in the order the notices commit
(:class:`~services.marketplace.book_watch.NoticeLedger`) — never a row id,
which two concurrent steps commit out of order. A client reconnecting with
``Last-Event-ID`` is sent every notice after it, then the live ones — none
lost, none twice. One from before the retention floor
(:data:`~services.marketplace.models.WATCH_NOTICE_KEEP`) — or naming no row
of this organization — is sent ``resync`` (re-read the watches' state and
the book, then take the stream from here) and continues from the ledger's
head. A stream opened with no ``Last-Event-ID`` starts at the head: a
``hello`` with the id it starts after.

**Budget.** An organization's ledger takes at most
``MARKETPLACE_BOOK_WATCH_NOTICES_PER_MINUTE`` notices a minute; the first
write past it adds one ``backlog`` event in place of the rest (re-read the
watches' state, as on ``resync``), and nothing more that minute
(:meth:`~services.marketplace.book_watch.NoticeLedger.write`).

**Admission.** Opening a stream counts against its principal's own rate
(the member or key opening it; ``MARKETPLACE_BOOK_STREAM_OPENS_PER_MINUTE``,
429) — a reconnect loop spends only its own budget, never the organization's
watch verbs or another member's reconnects. ``HEAD`` opens nothing. A stream holds a
request worker for its life, as a WebSocket does. A process serves at most
``MARKETPLACE_BOOK_STREAM_MAX_CONNECTIONS`` streams, never more than
``MARKETPLACE_BOOK_STREAM_WORKER_SHARE`` percent of its request workers nor
more than its workers less ``MARKETPLACE_BOOK_STREAM_WORKER_RESERVE``; past
it, 503 with ``Retry-After``. One organization holds at most
``MARKETPLACE_BOOK_STREAM_PER_ORG`` of a process's streams (its members' and
keys' together): past it, 429 ``book_stream_org_cap`` — an organization with
many keys never takes the process's workers from the others
(``hyperdjango_marketplace_watch_stream_refused_total{reason}``).
One stream per principal of an organization per PROCESS (behind a load
balancer two processes may each hold one, each carrying every notice): a new
one of the same principal on the same process SUPERSEDES the old, which is
sent ``superseded`` and ends — a client reconnecting after a network drop is
never locked out by its own half-dead stream, and another member's loop never
supersedes it. A ``heartbeat`` every
``MARKETPLACE_BOOK_STREAM_HEARTBEAT_SECONDS``; after
``MARKETPLACE_BOOK_STREAM_MAX_SECONDS`` the stream sends ``reconnect`` and
ends (resume with ``Last-Event-ID``).

:class:`WatchStream` is a pinned class, never an async generator: however
the stream ends — the client gone, superseded, its lifetime out, or never
started at all — ``aclose`` gives its admission back and unsubscribes.
"""

import asyncio
import threading
from dataclasses import dataclass, field
from time import monotonic

from hyperdjango import HyperApp
from hyperdjango.channels import ChannelBridge, Message, Overflow
from hyperdjango.conf import (
    SettingDefinition,
    get_setting,
    register_setting,
    resolve_thread_count,
)
from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.generations import database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.keybuilder import injective_join
from hyperdjango.ratelimit import admit
from hyperdjango.ratelimit_client import (
    RETRY_AFTER,
    QuotaPolicy,
    ServiceLimit,
    refusal_headers,
    retry_after_value,
)
from hyperdjango.telemetry.metrics import CounterVec, Gauge
from hyperdjango.types import JSONValue
from services.marketplace.book_watch import WATCH_STREAM_CHANNEL, ledger_head
from services.marketplace.models import WatchNotice

MAX_CONNECTIONS = "MARKETPLACE_BOOK_STREAM_MAX_CONNECTIONS"
WORKER_RESERVE = "MARKETPLACE_BOOK_STREAM_WORKER_RESERVE"
HEARTBEAT_SECONDS = "MARKETPLACE_BOOK_STREAM_HEARTBEAT_SECONDS"
OPENS_PER_MINUTE = "MARKETPLACE_BOOK_STREAM_OPENS_PER_MINUTE"
PER_ORG = "MARKETPLACE_BOOK_STREAM_PER_ORG"
WORKER_SHARE = "MARKETPLACE_BOOK_STREAM_WORKER_SHARE"
MAX_SECONDS = "MARKETPLACE_BOOK_STREAM_MAX_SECONDS"

register_setting(
    SettingDefinition(
        name=MAX_CONNECTIONS,
        type=int,
        default=64,
        min_value=1,
        max_value=100_000,
        description="market-watch streams one process serves at once",
    )
)
register_setting(
    SettingDefinition(
        name=WORKER_RESERVE,
        type=int,
        default=4,
        min_value=0,
        max_value=4096,
        description="request workers market-watch streams never take",
    )
)
register_setting(
    SettingDefinition(
        name=PER_ORG,
        type=int,
        default=4,
        min_value=1,
        max_value=100_000,
        description="market-watch streams one organization holds in one process",
    )
)
register_setting(
    SettingDefinition(
        name=WORKER_SHARE,
        type=int,
        default=25,
        min_value=1,
        max_value=100,
        description="percent of a process's request workers market-watch "
        "streams may hold",
    )
)
register_setting(
    SettingDefinition(
        name=OPENS_PER_MINUTE,
        type=int,
        default=30,
        min_value=1,
        max_value=100_000,
        description="market-watch streams one principal (member or key) may "
        "open per minute",
    )
)
register_setting(
    SettingDefinition(
        name=HEARTBEAT_SECONDS,
        type=int,
        default=15,
        min_value=1,
        max_value=300,
        description="seconds between a market-watch stream's heartbeats (each "
        "also reads the ledger)",
    )
)
register_setting(
    SettingDefinition(
        name=MAX_SECONDS,
        type=int,
        default=3600,
        min_value=10,
        max_value=86_400,
        description="the longest one market-watch stream runs before it asks "
        "the client to reconnect",
    )
)

PAGE = 500
"""The most notices one ledger read sends."""

STREAMS = Gauge(
    "hyperdjango_marketplace_watch_streams",
    "Market-watch streams this process is serving",
)
STREAM_REFUSED = CounterVec(
    "hyperdjango_marketplace_watch_stream_refused_total",
    "Market-watch streams refused, by reason (capacity)",
    ["reason"],
)
STREAM_ENDED = CounterVec(
    "hyperdjango_marketplace_watch_stream_ended_total",
    "Market-watch streams ended, by why (closed, superseded, lifetime)",
    ["reason"],
)


class StreamsFull(HTTPException):
    """No stream slot left in this process: 503 with ``Retry-After``."""

    def __init__(self, retry: int) -> None:
        # The base is named rather than reached through super(): see
        # HTTPException.
        HTTPException.__init__(
            self,
            503,
            "this server is serving as many market-watch streams as it may",
            {RETRY_AFTER: retry_after_value(retry)},
            {"stream": ["capacity"]},
        )


class StreamsPerOrg(HTTPException):
    """The organization holds as many streams in this process as it may: 429
    with ``Retry-After`` (a stream of its own ends, or re-open the same
    member's or key's, which supersedes it)."""

    def __init__(self, per_org: int, retry: int) -> None:
        # The base is named rather than reached through super(): see
        # HTTPException.
        HTTPException.__init__(
            self,
            429,
            f"an organization holds at most {per_org} market-watch streams "
            "on this server",
            {RETRY_AFTER: retry_after_value(retry)},
            {"stream": ["book_stream_org_cap"]},
        )


class StreamOpensTooFast(HTTPException):
    """More stream opens than the principal's rate: 429 with
    ``Retry-After`` and the IETF limit headers."""

    def __init__(self, per_minute: int, retry: int) -> None:
        name = "book_stream_rate"
        headers = refusal_headers(
            QuotaPolicy(name=name, quota=per_minute, window_seconds=60),
            ServiceLimit(policy_name=name, remaining=0, reset=retry),
            retry,
        )
        # The base is named rather than reached through super(): see
        # HTTPException.
        HTTPException.__init__(
            self,
            429,
            f"at most {per_minute} stream opens a minute per member or key",
            headers,
            {"stream": [name]},
        )


async def admit_stream_open(org_id: int, who: str) -> None:
    """Count one stream open by ``who`` (``user:<id>`` or ``key:<id>``) of
    ``org_id`` — 429 past its rate."""
    per_minute = int(get_setting(OPENS_PER_MINUTE))
    admission = await admit(
        injective_join(["mkt-book-stream", str(org_id), who]), per_minute, 60
    )
    if not admission.allowed:
        raise StreamOpensTooFast(per_minute, max(1, admission.reset))


def capacity() -> int:
    """The most streams this process may serve: the setting, and never more
    than its share of its request workers, nor its workers less the
    reserve."""
    workers = resolve_thread_count().resolved
    return max(
        0,
        min(
            int(get_setting(MAX_CONNECTIONS)),
            workers * int(get_setting(WORKER_SHARE)) // 100,
            workers - int(get_setting(WORKER_RESERVE)),
        ),
    )


@dataclass(slots=True, eq=False)
class StreamHub:
    """This process's streams: how many, the newest per (database,
    organization), and each organization's live bridges — woken through
    :meth:`~hyperdjango.channels.ChannelBridge.deliver`, the one crossing any
    thread may call (the listener's, or a request thread superseding)."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    serving: int = 0
    per_org: dict[tuple[str, int], int] = field(default_factory=dict)
    newest: dict[tuple[str, int, str], int] = field(default_factory=dict)
    issued: int = 0
    bridges: dict[int, dict[int, ChannelBridge]] = field(default_factory=dict)

    def admit(self, tag: str, org_id: int, who: str) -> int:
        """A slot for a new stream of ``who`` in ``org_id`` (it supersedes
        that principal's one before it), or 503 (the process is full) or 429
        (the organization holds its share — a principal re-opening its own
        stream supersedes it, and is never refused by that)."""
        with self.lock:
            if self.serving >= capacity():
                STREAM_REFUSED.inc_tuple(("capacity",))
                raise StreamsFull(int(get_setting(HEARTBEAT_SECONDS)))
            held = self.per_org.get((tag, org_id), 0)
            per_org = int(get_setting(PER_ORG))
            if held >= per_org and (tag, org_id, who) not in self.newest:
                STREAM_REFUSED.inc_tuple(("org_cap",))
                raise StreamsPerOrg(per_org, int(get_setting(HEARTBEAT_SECONDS)))
            self.per_org[(tag, org_id)] = held + 1
            self.serving += 1
            self.issued += 1
            ticket = self.issued
            self.newest[(tag, org_id, who)] = ticket
            STREAMS.set(self.serving)
        # The stream this one supersedes finds out now, not at its heartbeat.
        self.wake(org_id)
        return ticket

    def current(self, tag: str, org_id: int, who: str, ticket: int) -> bool:
        """Whether ``ticket`` is still ``who``'s newest stream in ``org_id``."""
        return self.newest.get((tag, org_id, who)) == ticket

    def release(self, tag: str, org_id: int, who: str, ticket: int) -> None:
        with self.lock:
            self.serving -= 1
            left = self.per_org.get((tag, org_id), 0) - 1
            if left > 0:
                self.per_org[(tag, org_id)] = left
            else:
                self.per_org.pop((tag, org_id), None)
            if self.newest.get((tag, org_id, who)) == ticket:
                del self.newest[(tag, org_id, who)]
            STREAMS.set(self.serving)

    def attach(self, org_id: int, ticket: int, bridge: ChannelBridge) -> None:
        """Wake ``bridge`` whenever ``org_id``'s notices move."""
        with self.lock:
            self.bridges.setdefault(org_id, {})[ticket] = bridge

    def detach(self, org_id: int, ticket: int) -> None:
        with self.lock:
            held = self.bridges.get(org_id)
            if held is not None:
                held.pop(ticket, None)
                if not held:
                    del self.bridges[org_id]

    def wake(self, org_id: int) -> None:
        """Wake ``org_id``'s streams in this process — any thread, never
        blocking (a bridge's queue holds one wake; a second supersedes it)."""
        with self.lock:
            held = tuple(self.bridges.get(org_id, {}).values())
        wake = Message(_org_channel(org_id), org_id)
        for bridge in held:
            bridge.deliver(wake)

    def on_notify(self, channel: str, payload: str) -> None:
        """The LISTEN callback: a payload that is not an organization id is
        no wake of ours (and never an error on the listener's thread)."""
        if payload.isascii() and payload.isdigit():
            self.wake(int(payload))


def _org_channel(org_id: int) -> str:
    return f"org-{org_id}"


HUB = StreamHub()
"""The process's one hub."""


async def _resumable(org_id: int, last_id: int, db: Database) -> bool:
    """Whether a client that read ``last_id`` may be sent what came after:
    ``last_id`` is 0 (it read nothing), the organization's committed head
    (nothing came after it — whether or not the retention sweep has since
    taken the notice there), or a notice of this organization still in the
    ledger. Else the sweep (or a position this organization never gave out)
    may hide a gap, and the client must resync."""
    if last_id == 0 or last_id == await ledger_head(org_id, db):
        return True
    return (
        await WatchNotice.objects.using(db)
        .filter(org_id=org_id, position=last_id)
        .exists()
    )


def _frame(notice: WatchNotice) -> dict[str, JSONValue]:
    return {
        "id": str(notice.position),
        "event": notice.event,
        "data": notice.payload,
    }


@dataclass(slots=True, eq=False)
class WatchStream:
    """One organization's stream, as server-sent events (module docstring).

    Built by the route AFTER admission (so a refusal is a status, not an
    event); ``aclose`` releases the slot and the wake subscription, started
    or not."""

    db: Database
    tag: str
    org_id: int
    who: str
    ticket: int
    last_id: int | None
    after: int = 0
    deadline: float = 0.0
    bridge: ChannelBridge | None = None
    queued: list[dict[str, JSONValue]] = field(default_factory=list)
    started: bool = False
    ended: bool = False
    closed: bool = False
    behind: bool = False

    def __aiter__(self) -> WatchStream:
        return self

    async def _start(self) -> None:
        self.started = True
        self.deadline = monotonic() + int(get_setting(MAX_SECONDS))
        # Subscribe FIRST, then read the head: a notice landing between the
        # two is in the read (it is past the position) and wakes the bridge — a
        # spare wake, never a lost notice.
        self.bridge = ChannelBridge(max_queue=1, overflow=Overflow.SUPERSEDE)
        HUB.attach(self.org_id, self.ticket, self.bridge)
        if self.last_id is None:
            self.after = await ledger_head(self.org_id, self.db)
            self.queued.append(self._at("hello"))
        elif await _resumable(self.org_id, self.last_id, self.db):
            self.after = self.last_id
        else:
            self.after = await ledger_head(self.org_id, self.db)
            self.queued.append(self._at("resync"))

    async def _read(self) -> None:
        rows = (
            await WatchNotice.objects.using(self.db)
            .filter(org_id=self.org_id, position__gt=self.after)
            .order_by("position")
            .limit(PAGE)
            .all()
        )
        for row in rows:
            self.queued.append(_frame(row))
            self.after = row.position
        # A full page may have more behind it: read on as soon as it is
        # sent, never a heartbeat later.
        self.behind = len(rows) == PAGE

    def _end(self, event: str, reason: str) -> dict[str, JSONValue]:
        self.ended = True
        STREAM_ENDED.inc_tuple((reason,))
        return self._at(event)

    def _at(self, event: str) -> dict[str, JSONValue]:
        """An event that carries no notice, its SSE ``id`` the ledger
        position the stream reads after: a client (an EventSource keeps the
        last ``id`` it saw) reconnecting after it resumes from exactly here —
        never from a newer head that would skip what committed in between."""
        after = str(self.after)
        return {"event": event, "id": after, "data": after}

    async def __anext__(self) -> dict[str, JSONValue]:
        if self.closed or self.ended:
            raise StopAsyncIteration
        if not self.started:
            await self._start()
            await self._read()
        while not self.queued:
            if not HUB.current(self.tag, self.org_id, self.who, self.ticket):
                return self._end("superseded", "superseded")
            if self.behind:
                await self._read()
                continue
            left = self.deadline - monotonic()
            if left <= 0:
                return self._end("reconnect", "lifetime")
            bridge = self.bridge
            if bridge is None:
                raise StopAsyncIteration
            try:
                await asyncio.wait_for(
                    bridge.get(),
                    timeout=min(left, int(get_setting(HEARTBEAT_SECONDS))),
                )
            except TimeoutError:
                await self._read()
                if not self.queued:
                    return self._at("heartbeat")
                continue
            await self._read()
        return self.queued.pop(0)

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.bridge is not None:
            HUB.detach(self.org_id, self.ticket)
            self.bridge.close()
        HUB.release(self.tag, self.org_id, self.who, self.ticket)
        if not self.ended:
            STREAM_ENDED.inc_tuple(("closed",))


def last_event_id(raw: str) -> int | None:
    """``Last-Event-ID`` read strictly: digits only (a ledger position), else as
    if absent — a header this server never sent resumes nothing."""
    if raw and raw.isascii() and raw.isdigit() and len(raw) <= 19:
        return int(raw)
    return None


def open_stream(
    org_id: int, who: str, last_id: int | None, db: Database
) -> WatchStream:
    """Admit a stream for ``who`` (``user:<id>`` or ``key:<id>``) of
    ``org_id`` (503 past capacity) and build it."""
    tag = database_tag(db)
    ticket = HUB.admit(tag, org_id, who)
    return WatchStream(db, tag, org_id, who, ticket, last_id)


def install_watch_streams(app: HyperApp) -> None:
    """LISTEN for stream notices in this process, for as long as ``app``
    serves."""

    @app.on_startup
    async def _listen_watch_streams() -> None:
        app.listen(WATCH_STREAM_CHANNEL, HUB.on_notify)


for _cls in (StreamHub, WatchStream, StreamsFull):
    pin_class(_cls)
