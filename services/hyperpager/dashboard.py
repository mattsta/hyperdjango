"""The incident dashboard (plan row D1).

    GET  /incidents?service_id=&urgency=&state=   → The organization's incidents, newest first, filtered
    GET  /incidents/rows?…                         → The same rows alone (the page's live refresh, htmx)
    GET  /incidents/events                         → Server-Sent Events: one hint per incident move
    POST /incidents/bulk                           → Acknowledge or resolve the selected incidents

Live: every incident transition the bus publishes (``bus.publish``, the one
writer's moves) becomes a hint ``{"incident_id", "kind", "seq"}`` on the
organization's channel, published after the transition commits — so a page
never refreshes to a move that rolled back. The channel's name is the
organization the TRANSITION belongs to, never one a client named (brief
§5.2 trap 5), and the stream subscribes to the organization the request acts
in (the tenant middleware's, membership-checked by the guard). On the
platform's ``PgChannelLayer`` a move on any replica reaches the dashboards of
every replica.

Admission: an open stream holds a worker thread for as long as it is open,
so a replica serves at most ``resolved workers − worker reserve`` streams
(the ingest path, the one-time links and the probes keep the rest) and one
person at most ``streams per person`` (``dashboard_stream_worker_reserve``,
``dashboard_streams_per_person`` in the service's configuration); a stream
past either is
answered with one ``refused`` event (``retry`` set) and ends at once, freeing
its worker — counted in ``hyperdjango_pager_dashboard_streams_refused_total{reason}``,
open streams in ``hyperdjango_pager_dashboard_streams_open``. An open stream asks
again every ``dashboard_reauthorize_seconds`` whether its session still names
its person and the person is still an active member — on the stream's own
schedule, whether or not hints arrived in between, so a busy organization's
streams are re-checked as often as an idle one's; one that does not ends with
an ``ended`` event naming why (``{"reason": "session"}``, or
``{"reason": "membership", "org": <its name>}``;
``hyperdjango_pager_dashboard_streams_ended_total{reason}``, and one INFO
line), so a sign-out, an ended session or a removed membership stops the
hints. A stream whose live channel closes under it ends the same way with
``{"reason": "channel"}`` and a short ``retry``: the one ending a browser
reconnects from on its own. A replica that is shutting down ends every open
stream with ``{"reason": "shutdown"}`` and a ``retry`` before it drains — the
platform's ``Response.sse`` does it (:mod:`hyperdjango.shutdown`), with no code
here; the page reconnects after the hint, to a replica still serving. A
refusal's data carries its ``retry_ms`` too,
the wait a page that retries by itself keeps (``static/live.js`` is the
page's side: it says which ending it was and reconnects only where that can
succeed).

Bulk acknowledge and resolve call the same verbs the API does
(:func:`services.hyperpager.incidents.acknowledge` / ``resolve``), one
incident at a time, each with its own actor and audit; an incident that has
already moved past the action is skipped and counted, never an error for the
others.

Keyboard: ``j``/``k`` move between rows, ``x`` selects, ``a`` acknowledges
and ``r`` resolves the selection, ``/`` focuses the filter
(``static/dashboard.js``).
"""

import asyncio
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.body import QueryParams
from hyperdjango.channels import ChannelBridge, Message, Overflow, get_channel_layer
from hyperdjango.conf import resolve_thread_count
from hyperdjango.database import Database, get_db
from hyperdjango.guard import HandshakeIdentity, Require, guard
from hyperdjango.htmx import is_htmx, vary_on_htmx
from hyperdjango.logging import logger
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_dumps
from hyperdjango.orgs import Organization, require_org_id
from hyperdjango.orgs.roster import active_members
from hyperdjango.response import Response
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.bus import Sink, Subject, Transition, register_sink
from services.hyperpager.incidents import (
    IncidentNotFound,
    IncidentRefused,
    acknowledge,
    resolve,
)
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.incidents import Incident, IncidentState, Urgency

ROWS_MAX = 200
"""The most incidents one dashboard page shows (newest first)."""

BULK_MAX = 100
"""The most incidents one bulk action moves."""

_SSE_QUEUE_MAX = 64
"""Hints buffered for one slow dashboard before the newest are dropped — a
dropped hint costs nothing: the next refresh reads the rows whole."""

STREAM_RETRY_MS = 30_000
"""The ``retry`` a refused stream tells the browser's EventSource to wait."""

CHANNEL_RETRY_MS = 5_000
"""The ``retry`` a stream whose live channel closed tells the browser: the
page reconnects after it and reads the rows again (a hint sent while it was
away is not replayed)."""

CHANNEL = "channel"
"""The ``ended`` reason of a stream whose live channel closed under it."""

type SseEvent = dict[str, str | int]
"""One Server-Sent Event as ``Response.sse`` frames it."""

_streams_open = _tel_metrics.Gauge(
    "hyperdjango_pager_dashboard_streams_open",
    "Dashboard SSE streams open on this replica (each holds a worker thread)",
)
_streams_refused = _tel_metrics.CounterVec(
    "hyperdjango_pager_dashboard_streams_refused_total",
    "Dashboard SSE streams refused at admission, by the limit that refused them",
    ("reason",),
)
_streams_ended = _tel_metrics.CounterVec(
    "hyperdjango_pager_dashboard_streams_ended_total",
    "Open dashboard SSE streams ended by the server, by what ended "
    "(session, membership or channel)",
    ("reason",),
)


@dataclass
class StreamAdmission:
    """The dashboard streams a replica holds open: at most ``ceiling`` in all
    (None: the resolved worker count less ``worker_reserve``, read on first
    use) and ``per_person`` for one person; an open stream re-checks its
    session and membership every ``reauthorize_seconds``. Every stream's
    generator takes a place before it subscribes and gives it back in its
    ``finally``, so a place is held exactly while a worker is."""

    per_person: int
    worker_reserve: int
    reauthorize_seconds: float
    ceiling: int | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _open: int = 0
    _by_person: dict[int, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.per_person < 1 or self.worker_reserve < 1:
            raise ValueError(
                "dashboard_streams_per_person and dashboard_stream_worker_reserve "
                "must be at least 1"
            )
        if not 0 < self.reauthorize_seconds <= 3600:
            raise ValueError("dashboard_reauthorize_seconds must be in (0, 3600]")

    def _limit(self) -> int:
        if self.ceiling is None:
            self.ceiling = max(1, resolve_thread_count().resolved - self.worker_reserve)
        return self.ceiling

    def acquire(self, person: int) -> str | None:
        """Take a place for ``person``'s stream; None when taken, else the
        limit that refused it (``replica`` or ``person``)."""
        with self._lock:
            if self._open >= self._limit():
                return "replica"
            held = self._by_person.get(person, 0)
            if held >= self.per_person:
                return "person"
            self._open += 1
            self._by_person[person] = held + 1
            _streams_open.set(self._open)
            return None

    def release(self, person: int) -> None:
        """Give back the place ``person``'s stream held."""
        with self._lock:
            self._open -= 1
            left = self._by_person[person] - 1
            if left:
                self._by_person[person] = left
            else:
                del self._by_person[person]
            _streams_open.set(self._open)


@dataclass
class LiveFollow:
    """An open stream between its ``ready`` and its end: the hints ``bridge``
    carries, and a re-check (``ended_by``) every ``reauthorize_seconds`` on
    the stream's own schedule — a wait for the next hint never outlasts it
    and hints arriving faster than the interval never postpone it. Build it
    on the stream's loop."""

    bridge: ChannelBridge
    reauthorize_seconds: float
    ended_by: Callable[[], Awaitable[str | None]]
    _recheck_monotonic: float = 0.0

    def __post_init__(self) -> None:
        self._recheck_monotonic = (
            asyncio.get_running_loop().time() + self.reauthorize_seconds
        )

    async def next(self) -> Message | str:
        """The next hint, or why the stream ends: the reason a re-check
        names, or :data:`CHANNEL` when the bridge closed under it."""
        loop = asyncio.get_running_loop()
        while True:
            left = self._recheck_monotonic - loop.time()
            if left <= 0:
                reason = await self.ended_by()
                if reason is not None:
                    return reason
                self._recheck_monotonic = loop.time() + self.reauthorize_seconds
                continue
            try:
                message = await asyncio.wait_for(self.bridge.get(), left)
            except TimeoutError:
                continue
            return CHANNEL if message is None else message


def ended_event(reason: str, org_name: str) -> SseEvent:
    """The ``ended`` event of a stream ended for ``reason``: a membership
    ending names the organization (``org_name``) the person left; a channel
    ending carries :data:`CHANNEL_RETRY_MS`, the wait before the browser
    reconnects by itself."""
    data: dict[str, str] = {"reason": reason}
    if reason == "membership":
        data["org"] = org_name
    event: SseEvent = {"event": "ended", "data": fast_json_dumps(data).decode()}
    if reason == CHANNEL:
        event["retry"] = CHANNEL_RETRY_MS
    return event


LIVE_PREFIX = "pager.live."

_INCIDENT_ID_MAX = row_id_ceiling(Incident)
_SERVICE_ID_MAX = row_id_ceiling(PagerService)


def live_channel(org_id: int) -> str:
    """The channel an organization's incident hints are published on."""
    return f"{LIVE_PREFIX}{org_id}"


async def _deliver(transition: Transition, db: Database) -> None:
    """Publish the move's hint — ``Channel.publish`` inside the transition's
    transaction sends it when that transaction commits and drops it when it
    rolls back."""
    hint: JSONObject = {
        "incident_id": transition.subject_id,
        "kind": transition.kind,
        "seq": transition.seq,
    }
    await (
        get_channel_layer()
        .channel(live_channel(transition.org_id))
        .publish(hint, db=db)
    )


LIVE_SINK = Sink("live", _deliver, subjects=frozenset({Subject.INCIDENT}))


class DashboardQuery(QueryParams):
    """The filters: a service, an urgency, a state (all optional)."""

    service_id: int | None = VField(default=None, ge=1, le=_SERVICE_ID_MAX)
    urgency: Urgency | None = None
    state: IncidentState | None = None


class BulkIn(BaseModel):
    """``action`` (``acknowledge`` or ``resolve``) on the selected incidents."""

    action: str = VField(pattern=r"^(acknowledge|resolve)\Z")
    incident_ids: list[int] = VField(min_length=1, max_length=BULK_MAX)


def row(incident: Incident, services: dict[int, str]) -> JSONObject:
    return {
        "id": incident.id,
        "title": incident.title,
        "state": incident.state.value,
        "urgency": incident.urgency.value,
        "service": services.get(incident.service_id, f"service {incident.service_id}"),
        "service_id": incident.service_id,
        "alert_count": incident.alert_count,
        "triggered_at": format_datetime(incident.triggered_at),
    }


async def rows(query: DashboardQuery, db: Database) -> list[JSONObject]:
    """The filtered incidents of the organization the request acts in."""
    qs = Incident.objects.using(db)
    if query.service_id is not None:
        qs = qs.filter(service_id=query.service_id)
    if query.urgency is not None:
        qs = qs.filter(urgency=query.urgency)
    if query.state is not None:
        qs = qs.filter(state=query.state)
    found = await qs.order_by("-id").limit(ROWS_MAX).all()
    services = {
        s.id: s.name
        for s in await PagerService.objects.using(db)
        .filter(id__in=sorted({i.service_id for i in found}))
        .only("id", "name")
        .all()
    }
    return [row(i, services) for i in found]


def install_dashboard_routes(
    app: HyperApp,
    render: Callable[..., Response],
    auth: SessionAuth,
    admission: StreamAdmission,
) -> None:
    """Register the dashboard on ``app``; ``render(request, template, ctx)`` is
    the service's page renderer, ``auth`` the sessions an open stream is
    re-checked against, ``admission`` the replica's stream places. Registers
    the live sink."""
    register_sink(LIVE_SINK)
    identity = HandshakeIdentity(auth)
    members = (
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )

    @app.get("/incidents")
    @guard(*members)
    @vary_on_htmx
    async def incidents_page(request, query: DashboardQuery):
        """The dashboard: filters, the incidents, bulk actions, live."""
        db = get_db()
        context = {
            "rows": await rows(query, db),
            "query": query,
            "services": [
                {"id": s.id, "name": s.name}
                for s in await PagerService.objects.using(db)
                .order_by("name")
                .only("id", "name")
                .all()
            ],
            "urgencies": [u.value for u in Urgency],
            "states": [s.value for s in IncidentState],
        }
        template = (
            "_partials/incident_rows.html" if is_htmx(request) else "incidents.html"
        )
        return render(request, template, context)

    @app.get("/incidents/rows")
    @guard(*members)
    async def incident_rows(request, query: DashboardQuery):
        """The rows alone, for the page's refresh."""
        return render(
            request,
            "_partials/incident_rows.html",
            {"rows": await rows(query, get_db())},
        )

    @app.get("/incidents/events")
    @guard(*members)
    async def incident_events(request):
        """One SSE ``moved`` event per incident move in this organization
        (admission and re-checks: the module docstring)."""
        org_id = require_org_id()
        person = request.user.id
        cookie = {"cookie": request.headers.get("cookie", "")}
        channel = get_channel_layer().channel(live_channel(org_id))

        async def ended_by() -> str | None:
            """None while the stream may stay open, else what ended it: its
            ``session`` (signed out, expired, another person's) or the
            person's ``membership``."""
            principal = await identity.principal(cookie, request.path)
            if principal is None or principal.id != person:
                return "session"
            if not await active_members(get_db(), org_id, [person]):
                return "membership"
            return None

        async def stream() -> AsyncIterator[SseEvent]:
            refused = admission.acquire(person)
            if refused is not None:
                _streams_refused.inc_tuple((refused,))
                yield {
                    "event": "refused",
                    "data": fast_json_dumps(
                        {"reason": refused, "retry_ms": STREAM_RETRY_MS}
                    ).decode(),
                    "retry": STREAM_RETRY_MS,
                }
                return
            try:
                async with ChannelBridge(
                    max_queue=_SSE_QUEUE_MAX, overflow=Overflow.DROP_NEWEST
                ) as bridge:
                    bridge.subscribe(channel)
                    yield {"event": "ready", "data": "{}"}
                    follow = LiveFollow(bridge, admission.reauthorize_seconds, ended_by)
                    while True:
                        step = await follow.next()
                        if isinstance(step, Message):
                            yield {
                                "event": "moved",
                                "data": fast_json_dumps(step.data).decode(),
                            }
                            continue
                        _streams_ended.inc_tuple((step,))
                        logger.info(
                            "dashboard stream of person {p} in organization "
                            "{o} ended: {r}",
                            p=person,
                            o=org_id,
                            r=step,
                        )
                        org_name = ""
                        if step == "membership":
                            org = (
                                await Organization.objects.using(get_db())
                                .filter(id=org_id)
                                .only("id", "name")
                                .first()
                            )
                            org_name = "" if org is None else org.name
                        yield ended_event(step, org_name)
                        return
            finally:
                admission.release(person)

        return Response.sse(stream())

    @app.post("/incidents/bulk")
    @guard(*members)
    async def incidents_bulk(request, body: BulkIn):
        """Acknowledge or resolve each selected incident through its verb."""
        by = actor_of(request)
        verb = acknowledge if body.action == "acknowledge" else resolve
        moved: list[int] = []
        skipped: list[int] = []
        for incident_id in dict.fromkeys(body.incident_ids):
            if not 1 <= incident_id <= _INCIDENT_ID_MAX:
                skipped.append(incident_id)
                continue
            try:
                await verb(incident_id, by=by, db=get_db())
            except IncidentNotFound, IncidentRefused:
                skipped.append(incident_id)
                continue
            moved.append(incident_id)
        return Response.json(
            {"action": body.action, "moved": moved, "skipped": skipped}
        )


__all__ = [
    "BULK_MAX",
    "CHANNEL",
    "CHANNEL_RETRY_MS",
    "LIVE_SINK",
    "ROWS_MAX",
    "STREAM_RETRY_MS",
    "LiveFollow",
    "SseEvent",
    "ended_event",
    "install_dashboard_routes",
    "live_channel",
    "rows",
]
