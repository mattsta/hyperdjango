"""
HyperManager — Infrastructure Change-Notification Hub.

Producers publish metadata-only change records under hierarchical subjects;
subscribers learn a covered subject changed and re-fetch the changed state from
the producing system themselves (change records carry a nudge, never a payload).

The hub runs one of three delivery tiers, selected by two config fields
(see config.py). The DEFAULT is a live in-memory pub/sub: a publish assigns an
in-memory sequence and pushes the event straight to connected subscribers, with
a bounded ring for brief-reconnect catch-up. ledger_mode=True instead opts into
the durable audited log — an append-only event ledger (its id is the feed position)
that subscribers pull in order, with the live WebSocket carrying only wake hints.
See ARCHITECTURE.md.

Run (setup + seed + serve on the registry's port):
    uv run hyper service run hypermanager

API:
    POST /v1/events                  → publish change record (publish grant)
    WS   /ws/feed?prefixes=a,b       → live feed (subscribe grant); the hello
                                       frame declares the tier's delivery model
    GET  /v1/events?after=N&prefix=  → ledger replay from position N:
                                       {entries, next_after, reset} (ledger mode only)
    GET  /v1/head                    → the gapless head position (ledger mode only)
    POST /v1/admin/identities|grants → provisioning (admin scope)
    GET  /health, /ready, /metrics, /admin/, /api/docs
"""

import contextlib
import sys
import threading
from collections.abc import Awaitable, Callable
from datetime import timedelta
from urllib.parse import parse_qs

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.service_identity import ServiceAccessLog, ServiceIdentityAuth
from hyperdjango.body import QueryParams, read_body, read_query
from hyperdjango.channels import (
    ChannelBridge,
    ChannelLayer,
    InMemoryChannelLayer,
    Message,
    Overflow,
    PgChannelLayer,
    error_frame,
    get_channel_layer,
    ws_frame,
    ws_pump,
)
from hyperdjango.clock import utc_now
from hyperdjango.conf import DEFAULTS, get_setting, require_setting
from hyperdjango.database import get_db
from hyperdjango.expressions import Q
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.limits import PageLimit
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.models import row_id_ceiling
from hyperdjango.mtls import MTLSTerminator
from hyperdjango.native import fast_json_dumps
from hyperdjango.openapi import mount_docs
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.telemetry.metrics import Gauge
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack

from .authz import Caller, TopicGrants, load_topic_grants
from .catchup import RESYNC, CatchupBuffer
from .config import load_hypermanager_config
from .models import (
    KIND_RE,
    SCOPE_ADMIN,
    AccessLog,
    ChangeEvent,
    ManagerIdentity,
    TopicGrant,
    prefix_covered,
    subject_matches,
    valid_prefix,
)
from .subjects import MAX_PREFIX_LEN, MAX_SUBJECT_LEN, PREFIX_PATTERN, SUBJECT_PATTERN

DEFAULTS["DATABASE_URL"] = app_database_url("hypermanager")
DATABASE_URL = get_setting("DATABASE_URL")

_DEBUG = bool(get_setting("DEBUG"))
_config = load_hypermanager_config()


app = HyperApp(
    title="HyperManager",
    database=DATABASE_URL,
    debug=_DEBUG,
    # require_setting (not get_setting): refuse to boot on the per-process
    # SECRET_KEY default — an empty/auto key silently weakens session, CSRF, and
    # signing, and the identity tokens models.py derives their keys from it.
    secret_key=require_setting("SECRET_KEY", min_length=32),
    site_config=_config,
)

# The access trail and the service-identity authority. Every gated action —
# publish, replay, feed connect, admin, and every denial — writes one access
# row through the platform's batched writer; the authority resolves a bearer
# token or mTLS client certificate to a principal carrying its topic grants
# (cached per identity for caller_cache_ttl_seconds seconds) and audits its own
# denials. ``install`` registers the periodic flush and the shutdown drain.
_access = ServiceAccessLog(
    AccessLog,
    flush_interval_seconds=_config.audit_flush_interval_seconds,
    flush_batch=_config.audit_flush_batch,
)
_access.install(app)
_auth: ServiceIdentityAuth[ManagerIdentity, TopicGrants] = ServiceIdentityAuth(
    ManagerIdentity,
    grants=load_topic_grants,
    access_log=_access,
    cache_ttl_seconds=_config.caller_cache_ttl_seconds,
)

_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    # The metric bodies expose the hub's traffic SHAPE — per-(action, outcome)
    # access volume, grant-cache hit/miss counts, and the live subscriber gauge
    # — but never a subject. The shape is still privileged: the platform's one
    # /metrics, admitted by the scrape token (TELEMETRY_SCRAPE_TOKEN) or a
    # service identity holding the `metrics` scope; anything else is the
    # unified 404, recorded in the security log and as a metrics/denied access
    # row. /health and /ready stay open.
    app.mount_metrics(_telemetry.prometheus_sink.handler, identities=_auth)


# Callers present a service identity on every request: no session, no CSRF.
use_web_stack(app, WebProfile.API)

FEED_SUBSCRIBERS = Gauge(
    "hypermanager_feed_subscribers",
    "Live-feed WebSocket subscribers currently connected.",
)


def _wake_channel(subject_or_prefix: str) -> str:
    """Shard the wake fan-out by the first subject segment. A publish notifies
    only the subscribers watching that domain instead of every subscriber, so
    per-publish work scales with same-domain listeners, not the whole hub."""
    first = subject_or_prefix.lstrip("/").split("/", 1)[0]
    return f"hm:wake:{first}"


# Coarse capability on the identity: "feed" gates the change-notification API
# (publish, replay, head, live feed); "admin" gates provisioning. Fine-grained
# publish/subscribe authorization is by prefix grant on top of the scope.
SCOPE_FEED = "feed"

# Delivery tier, chosen once at boot from the two config selectors (see
# HyperManagerConfig). ledger_mode picks the durable audited log; otherwise the
# ring size picks catch-up (bounded reconnect replay) vs pure ephemeral. The
# in-memory buffer owns the seq + ring for the two non-ledger tiers and is unused
# (and reset to empty every restart) in ledger mode.
_LEDGER_MODE = _config.ledger_mode
if _LEDGER_MODE:
    _FEED_MODE = "ledger"
    _catchup: CatchupBuffer | None = None
else:
    _FEED_MODE = "catchup" if _config.catch_up_ring_size > 0 else "ephemeral"
    _catchup = CatchupBuffer(ring_size=_config.catch_up_ring_size)


async def _audit(source, caller: Caller, *, action: str, outcome: str, subject=""):
    """One access row for ``caller``'s ``action``: its true outcome."""
    await _access.record(
        source, action=action, outcome=outcome, principal=caller, subject=subject
    )


async def _gate(source, *, action: str, scope: str | None = None) -> Caller:
    """Authenticate + scope-authorize or raise; the authority audits its OWN
    denials (bad/absent credential, missing scope). Passing writes no row:
    passing the gate is not the action's outcome — each handler writes exactly
    one outcome row (ok after the work commits, denied when it raises) so the
    trail reflects what actually happened, not merely that auth succeeded."""
    return await _auth.gate(source, action=action, scope=scope)


def _event_dict(ev: ChangeEvent) -> JSONObject:
    return {
        "id": ev.id,
        "producer": ev.producer,
        "subject": ev.subject,
        "kind": ev.kind,
        "metadata": ev.metadata,
        "at": ev.created_at.isoformat(),
    }


# Publishes are serialized end-to-end by ONE transaction-scoped advisory lock,
# locked_key(HM_GATE_NAMESPACE), taken as the first statement of every publish
# transaction. Postgres auto-releases a transaction-scoped advisory lock at
# COMMIT or ROLLBACK, so the gate can never leak onto a pooled connection — there
# is no finally, and nothing depends on the pool's session reset. Serializing the
# whole publish transaction means that while any publish's row is uncommitted no
# other publish can be mid-flight (they block on the gate), so a row's SERIAL id
# commits in sequence order and a committed id can never have an uncommitted
# LOWER sibling. That makes max(committed id) an exact, gapless replay ceiling
# (see _safe_replay_ceiling) with no pg_locks scan. The gate is the platform's
# name lock (hyperdjango.locks): scoped to this schema, whose hm_events ledger
# it orders, so a hypermanager in another schema of the same database publishes
# without waiting for this one.
HM_GATE_NAMESPACE = "hypermanager.publish"


# ── Request bodies ───────────────────────────────────────────────────────────
#
# Read with ``read_body`` inside each handler's audited ``try`` rather than as
# typed parameters: every access is audited, a refused body included, and a
# parameter is refused before the handler — and its audit — runs.


class PublishBody(ValidatedModel):
    subject: str = VField(max_length=MAX_SUBJECT_LEN, pattern=SUBJECT_PATTERN)
    kind: str = VField(pattern=KIND_RE.pattern)
    metadata: dict[str, JSONValue] = VField(default_factory=dict)
    dedupe_key: str | None = VField(default=None, min_length=1, max_length=200)


class GrantBody(ValidatedModel):
    identity: str
    prefix: str = VField(max_length=MAX_PREFIX_LEN, pattern=PREFIX_PATTERN)
    publish: bool = VField(default=False, strict=True)
    subscribe: bool = VField(default=True, strict=True)


# ---------------------------------------------------------------------------
# Publish + replay
# ---------------------------------------------------------------------------


@app.get("/")
async def root(request):
    return Response.json({"service": "hypermanager", "api": "/v1", "feed": "/ws/feed"})


@app.post("/v1/events")
async def publish_event(request):
    """Publish a change record and push it to live subscribers.

    Authorization, validation, idempotency, and audit hold identically across
    every tier; only the persistence + fan-out differ (``_LEDGER_MODE``):

    - Default (catch-up / ephemeral): assign an in-memory monotonic seq, append
      it to the bounded ring, and broadcast the event IN an ``event`` frame to
      connected subscribers whose prefixes cover the subject. No Postgres.
    - Ledger: append the durable ``ChangeEvent`` row under the serialize gate and
      broadcast a content-free wake hint; subscribers pull the event via replay.

    Idempotent when the body carries a ``dedupe_key``: a re-POST of the same
    logical publish (transport retry, drainer restart) returns the existing
    event's id instead of appending a second record. In ledger mode the
    per-producer unique ``(producer, dedupe_key)`` makes this hold even under a
    concurrent double-POST; in the in-memory tiers it is best-effort against a
    bounded recent-key set (see CatchupBuffer) — a different producer reusing the
    same key always lands its own event either way.
    """
    caller = await _gate(request, action="publish", scope=SCOPE_FEED)
    # The subject the audit row names: known once the body has validated.
    subject = ""
    try:
        body = await read_body(request, PublishBody)
        subject, kind, metadata = body.subject, body.kind, body.metadata
        dedupe_key = body.dedupe_key
        if len(fast_json_dumps(metadata)) > _config.metadata_max_bytes:
            raise HTTPException(400, "metadata too large (metadata-only feed)")
        if not caller.grants.may_publish(subject):
            raise HTTPException(403, f"No publish grant covering {subject!r}")
        if _LEDGER_MODE:
            record_id, created, frame = await _publish_ledger(
                caller.name, subject, kind, metadata, dedupe_key
            )
        else:
            record_id, created, frame = _publish_inmem(
                caller.name, subject, kind, metadata, dedupe_key
            )
    except HTTPException, ValidationError, ValidationErrors:
        await _audit(
            request, caller, action="publish", outcome="denied", subject=subject
        )
        raise
    except Exception:
        # A post-gate non-HTTPException failure (e.g. the ledger INSERT rejecting
        # a payload the size/grammar checks let through, such as a metadata
        # string carrying a NUL that JSONB cannot store) would otherwise 500 with
        # no audit row. Record its true "error" outcome before the generic
        # handler maps it to a 500.
        await _audit(
            request,
            caller,
            action="publish",
            outcome="error",
            subject=subject,
        )
        raise
    if created:
        # Fan out to same-domain subscribers only (sharded by first subject
        # segment). An idempotent replay creates nothing and so fans out nothing.
        #
        # Best-effort: the record is already persisted (a committed ledger row or
        # a committed ring entry), so a fan-out failure must NOT turn a successful
        # publish into a 500 — subscribers still converge (ledger via replay,
        # in-memory via reconnect catch-up). Log and proceed to the ok outcome.
        try:
            await get_channel_layer().channel(_wake_channel(subject)).publish(frame)
        # blind-except: the record is persisted; fan-out is a delivery hint only.
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "feed fan-out failed for {s} (record {i}, persisted): {e}",
                s=subject,
                i=record_id,
                e=str(exc),
            )
    await _audit(request, caller, action="publish", outcome="ok", subject=subject)
    return Response.json({"id": record_id}, status=201 if created else 200)


async def _publish_ledger(
    producer: str, subject: str, kind: str, metadata: dict, dedupe_key: str | None
) -> tuple[int, bool, dict]:
    """Durable ledger append under the serialize gate. Returns
    ``(event_id, created, wake_frame)``; the frame is a content-free wake hint
    (subject + committed id) — subscribers pull the event itself via replay."""
    db = get_db()
    if dedupe_key is not None:
        # Idempotent publish, scoped to THIS producer. The per-producer unique
        # (producer, dedupe_key) makes get_or_create return the existing ledger
        # row (created=False) for a replayed or concurrently-raced re-POST by the
        # same producer, and append exactly one row otherwise. ``producer`` is
        # part of the lookup (not just the defaults) so a different producer
        # reusing the same key never resolves to a foreign row. The transaction
        # takes the serialize gate FIRST, so its SERIAL id commits in sequence
        # order and the max(committed id) ceiling stays gapless.
        async with db.transaction():
            await locked_key(db, HM_GATE_NAMESPACE)
            event, created = await ChangeEvent.objects.get_or_create(
                producer=producer,
                dedupe_key=dedupe_key,
                defaults={"subject": subject, "kind": kind, "metadata": metadata},
            )
        return event.id, created, {"subject": subject, "id": event.id}
    # Non-dedupe publish: take the serialize gate, then append one row — both in
    # one transaction, so the gate is held until COMMIT and the SERIAL id commits
    # in sequence order.
    async with db.transaction():
        await locked_key(db, HM_GATE_NAMESPACE)
        event = ChangeEvent(
            producer=producer, subject=subject, kind=kind, metadata=metadata
        )
        await event.save()
    return event.id, True, {"subject": subject, "id": event.id}


def _publish_inmem(
    producer: str, subject: str, kind: str, metadata: dict, dedupe_key: str | None
) -> tuple[int, bool, dict]:
    """In-memory seq assignment + ring append (default tiers). Returns
    ``(seq, created, event_frame)``; the frame carries the event itself so a
    connected subscriber is delivered it directly, no replay pull."""
    seq, created = _catchup.append(
        subject, kind, metadata, producer=producer, dedupe_key=dedupe_key
    )
    frame = ws_frame("event", subject=subject, kind=kind, seq=seq, metadata=metadata)
    return seq, created, frame


def _prefix_q(prefixes) -> Q | None:
    """OR of subject-prefix predicates in SQL (subject column is indexed).

    Mirrors ``subject_matches`` EXACTLY, trailing slash included: a prefix
    ending in '/' covers the subtree ONLY (never the exact node), while one
    without covers the exact subject and its subtree. Emitting ``Q(subject=root)``
    unconditionally (after rstrip) leaked the exact node "a/b" to a subtree-only
    subscription "a/b/" on replay, contradicting the live-wake filter. Returns
    None when there are no prefixes (caller treats that as match-nothing, fail
    closed)."""
    q: Q | None = None
    for p in prefixes:
        if p.endswith("/"):
            # Subtree only: excludes the exact node (grant "a/b/" ⇏ "a/b").
            clause = Q(subject__startswith=p)
        else:
            clause = Q(subject=p) | Q(subject__startswith=p + "/")
        q = clause if q is None else (q | clause)
    return q


# The replay ceiling is simply max(committed id). Publishes are serialized by the
# transaction-scoped gate (see HM_GATE_NAMESPACE / publish_event), so while any
# publish's row is uncommitted no other publish transaction can be open — they
# block on the gate. A committed id therefore can never have an uncommitted LOWER
# sibling still about to appear: SERIAL id order equals commit order. The plain
# MVCC-visible max is then an exact, gapless horizon — an uncommitted row is
# invisible to this SELECT and so excluded automatically, and a rolled-back
# (burned) id leaves a permanent gap the ceiling correctly advances past. No
# pg_locks scan, no id/xid-order assumption.
_CEILING_SQL = "SELECT COALESCE(max(id), 0) FROM hm_events"


async def _safe_replay_ceiling() -> int:
    """Highest ledger id that is safe to replay right now: ``max(committed id)``.

    The SERIAL id is assigned at INSERT but a row only becomes visible at COMMIT.
    A transaction-scoped advisory gate serializes the whole publish transaction
    (see ``HM_GATE_NAMESPACE`` and ``publish_event``), so no two publishes ever
    interleave: while one publish's row is uncommitted no other publish can be
    mid-flight. Commit order therefore equals id order, so the largest
    MVCC-visible id can have no lower, still-in-flight sibling — replay stays
    gapless and at-least-once delivery holds under concurrent publishers. An
    uncommitted row is invisible to this query and so excluded automatically; a
    rolled-back id leaves a gap the ceiling simply steps past."""
    val = await get_db().query_val(_CEILING_SQL)
    return int(val or 0)


async def _replay(prefixes, after: int, limit: int) -> tuple[list[dict], int, int]:
    """One page of events after ``after`` whose subject matches ``prefixes``,
    filtered in SQL (the subject column is indexed).

    Returns ``(entries, next_after, raw_count)``. Because the prefix filter is
    pushed into the query, every returned row is visible, so ``raw_count``
    (== len(events)) is the correct pagination signal: page again iff
    ``raw_count == limit``. Filtering in Python after LIMIT (the old approach)
    let a diluted page end replay early and silently drop entitled events —
    the durable-ledger guarantee depended on fixing this. Replay is also capped
    at the gapless ceiling so a concurrently-committing lower id is never
    jumped. ``prefixes`` must already be authorized by the caller's grants."""
    q = _prefix_q(prefixes)
    if q is None:
        return [], after, 0
    ceiling = await _safe_replay_ceiling()
    rows = (
        await ChangeEvent.objects.filter(q, id__gt=after, id__lte=ceiling)
        .order_by("id")
        .limit(limit)
        .all()
    )
    out = [_event_dict(ev) for ev in rows]
    next_after = rows[-1].id if rows else after
    return out, next_after, len(rows)


def _authorized_prefixes(caller, requested: str) -> tuple[str, ...]:
    """Resolve the effective subscribe prefixes for a replay request: the
    caller's grants, optionally narrowed to a requested prefix (only if a
    grant covers it — fail closed)."""
    if requested:
        if any(prefix_covered(g, requested) for g in caller.grants.subscribe_prefixes):
            return (requested,)
        return ()
    return caller.grants.subscribe_prefixes


# The largest ledger id (the feed position), read from the ledger key's column
# type: a larger position names no event and, bound against the column, is an
# "out of range" error. The page size is the platform's (``PageLimit``,
# 1..REQUEST_MAX_LIMIT). An oversized value, or one that is not a number at
# all, is the unified 400 naming the parameter.
_EVENT_ID_MAX = row_id_ceiling(ChangeEvent)


class ReplayQuery(QueryParams):
    """GET /v1/events — the ledger position to read from, page size and prefix.

    Read with ``read_query`` inside the handler's audited ``try`` (as the
    bodies above are), so a refused query is audited as denied. An absent or
    empty number takes its default: ``after`` 0 (from the start), ``limit``
    the configured replay page, which also caps a larger one. ``limit=0`` is
    refused: a page of nothing is not a page."""

    after: int = VField(default=0, ge=0, le=_EVENT_ID_MAX)
    limit: PageLimit | None = None
    # Judged by ``valid_prefix`` in the handler — the one prefix grammar.
    prefix: str = ""


async def replay_events(request):
    """Ledger replay: everything after ``after`` the caller may subscribe to.

    Ledger-tier only (registered iff ``_LEDGER_MODE``): durable ordered replay is
    the durable log's contract. In the default tiers events are delivered in the
    feed frame, so this route does not exist and a pull 404s."""
    caller = await _gate(request, action="replay", scope=SCOPE_FEED)
    # The subject the audit row names, as sent — so a refused query is audited
    # against the prefix it asked for.
    prefix = request.query("prefix", "")
    try:
        # Read the query INSIDE the try so a refused value is a denied-audited
        # 400, never an audit-invisible one.
        query = read_query(request, ReplayQuery)
        prefix, after = query.prefix, query.after
        if prefix and not valid_prefix(prefix):
            raise HTTPException(400, "Invalid prefix")
        # Resolve the effective prefixes through the one coverage authority.
        # Parity with the WS feed (which 4003-closes an uncovered prefix): a
        # well-formed prefix the caller holds no subscribe grant on is a 403, not
        # an empty 200 — still fail closed (no rows leak), audited as denied.
        prefixes = _authorized_prefixes(caller, prefix)
        if prefix and not prefixes:
            raise HTTPException(403, f"No subscribe grant covering {prefix!r}")
        limit = min(
            _config.replay_limit if query.limit is None else query.limit,
            _config.replay_limit,
        )
        # If the caller is below the retention floor it missed trimmed events;
        # flag reset so it full-resyncs, and replay from the floor. The cached
        # floor first (no statement), then the shared marker read AFTER the
        # page: this replica's cache may be below a trim another replica made
        # (it learns of one only every FLOOR_REFRESH_SECONDS otherwise), and the
        # sweep persists the floor BEFORE it deletes -- so a page whose query
        # already missed deleted rows is followed by a marker read that sees
        # their floor. Below it, the page is redone from the floor as a reset.
        # A marker raised after the page's rows were read only over-reports a
        # reset (a harmless resync), never under-reports one.
        reset = after < _retention_floor
        if reset:
            after = _retention_floor
        events, latest, _raw = await _replay(prefixes, after, limit)
        floor = await _current_retention_floor()
        if after < floor:
            reset = True
            after = floor
            events, latest, _raw = await _replay(prefixes, after, limit)
    except HTTPException, ValidationError, ValidationErrors:
        await _audit(
            request,
            caller,
            action="replay",
            outcome="denied",
            subject=prefix,
        )
        raise
    except Exception:
        # A post-gate non-HTTPException failure (e.g. a DB error) would otherwise
        # 500 with no audit row at all — record its true "error" outcome so the
        # trail reflects what happened, then let the generic handler map it to 500.
        await _audit(
            request,
            caller,
            action="replay",
            outcome="error",
            subject=prefix,
        )
        raise
    await _audit(request, caller, action="replay", outcome="ok", subject=prefix)
    return Response.json({"entries": events, "next_after": latest, "reset": reset})


async def ledger_head(request):
    """GET /v1/head — ``{"head": N}``, the position a new watcher starts from
    (it asks ``/v1/events?after=N`` next)."""
    caller = await _gate(request, action="head", scope=SCOPE_FEED)
    # Hand out the gapless ceiling, not raw max(id): a watcher starting from this
    # position must never sit above an in-flight (assigned but not-yet-committed)
    # lower id, or that event would be skipped forever (positions never move back).
    ceiling = await _safe_replay_ceiling()
    await _audit(request, caller, action="head", outcome="ok")
    return Response.json({"head": ceiling})


# The durable replay/head endpoints exist only in the ledger tier. The default
# tiers deliver the event in the feed frame and keep no queryable durable log, so
# a pull to either path 404s — the mode-aware client tolerates that (it uses the
# hello-advertised tier, not these endpoints).
if _LEDGER_MODE:
    app.get("/v1/events")(replay_events)
    app.get("/v1/head")(ledger_head)


# ---------------------------------------------------------------------------
# Live feed
# ---------------------------------------------------------------------------
# Bounded live-delivery queue for the in-frame tiers: a subscriber that cannot
# keep up fills it, at which point the hub stops delivering past the gap and
# closes (1013) so the subscriber reconnects and catches up from the ring (or
# resyncs). This is the in-frame equivalent of the ledger feed's back-pressure —
# it never delivers an event past a hole it dropped.
_FEED_QUEUE_MAX = 2048


def _covering(prefixes: tuple[str, ...]) -> Callable[[Message], bool]:
    """The subscription filter for one connection: its exact prefixes (a wake
    shard narrows only by the first subject segment). Runs on the publisher's
    thread, before the message is queued."""

    def covered(msg: Message) -> bool:
        return any(subject_matches(p, msg.data["subject"]) for p in prefixes)

    return covered


def _event_seq(msg: Message) -> int:
    """An in-frame event's position: its in-memory sequence number."""
    return msg.data["seq"]


def _wake_frame(msg: Message) -> JSONObject:
    """The content-free ledger wake: the committed id the hub has reached."""
    return ws_frame("wake", head=msg.data["id"])


async def _subscribe_frame(_frame: dict) -> None:
    """The mode-aware client announces its subscription on connect. The ledger
    tier needs nothing from it: the prefixes came in the query string and
    delivery is the subscriber's replay pull."""


@app.websocket("/ws/feed")
async def feed(ws):
    """Live change feed. The delivery model is the hub's active tier, announced
    to the subscriber in the ``hello`` frame:

    - ledger — ``hello{mode:ledger,head}`` then content-free
      ``{"type":"wake","head":N}`` hints; the subscriber pulls the durable
      replay endpoint. Delivery and position advancement happen exclusively through
      replay, so a dropped or coalesced wake can never reorder or lose an event.
    - catchup / ephemeral — ``hello{mode,seq,resync}`` then the event itself in
      each ``{"type":"event",...}`` frame. Catchup first replays the exact events
      the reconnecting subscriber missed (from the in-memory ring), then streams
      live ones; ephemeral resyncs on every connect and streams live only.

    Auth, scope, and per-prefix grant authorization are identical across tiers;
    only the post-hello delivery differs. Delivery goes through the platform's
    ``ChannelBridge`` and ``ws_pump``: the wake shards' publisher threads hand
    each message to this connection's loop, bounded and counted, and the
    subscriptions end with the socket.
    """
    await ws.accept()
    try:
        # The gate audits its own denial with as much of the caller as it had
        # established (identity, method, fingerprint).
        caller = await _gate(ws, action="feed_connect", scope=SCOPE_FEED)
    except HTTPException as exc:
        await ws.send_json(error_frame(exc.detail))
        await ws.close(code=4001 if exc.status_code == 401 else 4003)
        return

    # No ok row yet: authN + scope passing is not the outcome of the connect.
    # Each denial below writes its own `denied` row, and the ok row is written
    # only once the subscription is established (one true outcome row per
    # connect, mirroring the _gate contract).
    #
    # Prefixes come from the query string (the mode-aware client also echoes them
    # in its subscribe frame; the two are identical). Authorizing here — before
    # any frame is read — keeps the denial path uniform across every tier.
    requested = [
        p
        for chunk in parse_qs(ws.query_string).get("prefixes", [])
        for p in chunk.split(",")
        if p
    ]
    for p in requested:
        if not valid_prefix(p) or not any(
            prefix_covered(g, p) for g in caller.grants.subscribe_prefixes
        ):
            await _audit(ws, caller, action="feed_connect", outcome="denied", subject=p)
            await ws.send_json(error_frame(f"No subscribe grant covering {p!r}"))
            await ws.close(code=4003)
            return
    prefixes = tuple(requested) or caller.grants.subscribe_prefixes
    if not prefixes:
        await _audit(ws, caller, action="feed_connect", outcome="denied")
        await ws.send_json(error_frame("No subscribe grants"))
        await ws.close(code=4003)
        return

    if _LEDGER_MODE:
        await _feed_ledger(ws, caller, prefixes)
    else:
        await _feed_inmem(ws, caller, prefixes)


async def _serve_feed(
    ws,
    caller: Caller,
    bridge: ChannelBridge,
    *,
    replay: list[dict] | None = None,
    encode: Callable[[Message], dict] | None = None,
    handlers: dict[str, Callable[[dict], Awaitable[None]]] | None = None,
) -> None:
    """Count the subscriber, write the connect's ok row, send the catch-up
    ``replay`` frames, then pump the bridge into the socket until either side
    ends. The gauge is released on every exit path; the bridge (and with it
    every channel subscription) closes with the socket."""
    FEED_SUBSCRIBERS.inc()
    try:
        await _audit(ws, caller, action="feed_connect", outcome="ok")
        for frame in replay or ():
            await ws.send_json(frame)
        await ws_pump(ws, bridge, handlers=handlers, encode=encode)
    finally:
        FEED_SUBSCRIBERS.dec()


async def _feed_ledger(ws, caller: Caller, prefixes: tuple[str, ...]) -> None:
    """Ledger tier: hello(head) → content-free wake hints. Delivery is the
    subscriber's replay pull; a wake is only a latency optimization, so a wake
    arriving while one is still unsent supersedes it (one slot,
    ``Overflow.SUPERSEDE``) — the subscriber replays from its own position
    regardless, so nothing is lost and nothing overflows."""
    layer = get_channel_layer()
    covered = _covering(prefixes)
    async with ChannelBridge(max_queue=1, overflow=Overflow.SUPERSEDE) as bridge:
        # Subscribe to the wake shards BEFORE computing/sending hello: an event
        # landing between the ceiling snapshot and the subscription would
        # otherwise get no wake frame and wait out the poll floor. A wake that
        # arrives before hello waits in the bridge and is sent after it.
        for name in {_wake_channel(p) for p in prefixes}:
            bridge.subscribe(layer.channel(name), filter_fn=covered)
        # The hello head is the gapless ceiling, not raw max(id): a subscriber
        # that adopts it must never sit above an in-flight lower id.
        ceiling = await _safe_replay_ceiling()
        await ws.send_json(ws_frame("hello", mode="ledger", head=ceiling))
        await _serve_feed(
            ws,
            caller,
            bridge,
            encode=_wake_frame,
            handlers={"subscribe": _subscribe_frame},
        )


async def _feed_inmem(ws, caller: Caller, prefixes: tuple[str, ...]) -> None:
    """Default tiers: deliver each event IN the frame. Catchup replays the exact
    missed events (from the ring) before going live; ephemeral resyncs and goes
    straight live. The subscribe frame carries the reconnect resume key."""
    # Read the subscribe frame for the resume key (last_seq) and the incarnation
    # token (epoch) it was last delivered under. The mode-aware client sends them
    # immediately after connect; a peer that sends nothing is reaped by the
    # receive idle deadline. A malformed/absent frame → no resume point (fresh
    # subscriber → resync), which is always safe. A stale epoch (from a previous
    # hub incarnation) makes the resume unrecoverable no matter what last_seq
    # holds, so a burst that climbed back into the stale seq range cannot be
    # misreplayed as this client's catch-up.
    last_seq: int | None = None
    client_epoch: str | None = None
    with contextlib.suppress(Exception):
        sub = await ws.receive_json()
        if isinstance(sub, dict):
            if isinstance(sub.get("last_seq"), int):
                last_seq = sub["last_seq"]
            if isinstance(sub.get("epoch"), str):
                client_epoch = sub["epoch"]

    layer = get_channel_layer()
    covered = _covering(prefixes)
    # A slow consumer that fills the queue closes the bridge (Overflow.CLOSE) and
    # ws_pump closes the socket 1013, so the subscriber reconnects and catches up
    # from the ring — the hub never delivers an event past a hole it dropped.
    async with ChannelBridge(
        max_queue=_FEED_QUEUE_MAX, overflow=Overflow.CLOSE
    ) as bridge:
        # Subscribe BEFORE snapshotting the ring so an event landing in the
        # subscribe→snapshot window is not lost: it is covered by the replay
        # snapshot (seq <= boundary) AND arrives through the bridge, which then
        # skips it (resume_after), so it is delivered exactly once.
        for name in {_wake_channel(p) for p in prefixes}:
            bridge.subscribe(layer.channel(name), filter_fn=covered)
        # The replay/live boundary: events at seq <= boundary are covered by the
        # catchup replay (or the ephemeral resync); live delivery is seq >
        # boundary. The replay list + boundary are taken atomically so no event
        # falls between them.
        if _FEED_MODE == "catchup":
            missed, boundary = _catchup.snapshot(last_seq, prefixes, epoch=client_epoch)
            resync = missed is RESYNC
        else:  # ephemeral: no ring, always resync on connect
            missed = RESYNC
            resync = True
            boundary = _catchup.current_seq()
        bridge.resume_after(_event_seq, boundary)
        # The epoch lets a reconnecting client detect a hub restart: a new
        # incarnation mints a fresh epoch, so a client resuming under the old one
        # is told to resync even if its stale last_seq now sits inside the new
        # seq range.
        await ws.send_json(
            ws_frame(
                "hello",
                mode=_FEED_MODE,
                seq=boundary,
                epoch=_catchup.epoch,
                resync=resync,
            )
        )
        # Catchup replay: exactly the missed events (seq > last_seq matching the
        # subscriber's prefixes), in order, as event frames.
        replay = (
            []
            if resync
            else [
                ws_frame(
                    "event",
                    subject=ev.subject,
                    kind=ev.kind,
                    seq=ev.seq,
                    metadata=ev.metadata,
                )
                for ev in missed
            ]
        )
        await _serve_feed(ws, caller, bridge, replay=replay)


# ---------------------------------------------------------------------------
# Admin provisioning (admin scope)
# ---------------------------------------------------------------------------


# Identity provisioning is the platform's: mint (with an explicit, audited
# `reactivate` for a revoked name — a revoked name is never silently
# re-mintable), revoke, and rotate with an overlap so a fleet can roll a token
# without an outage. Each writes one access row naming the identity in
# `subject`.
_auth.mount_identity_admin(
    app,
    prefix="/v1/admin/identities",
    scope=SCOPE_ADMIN,
    default_scopes=SCOPE_FEED,
    target_field="subject",
)


@app.post("/v1/admin/grants")
async def upsert_grant(request):
    caller = await _gate(request, action="admin_grant", scope=SCOPE_ADMIN)
    # Grant target descriptor for the audit trail: which identity, which prefix.
    grant_desc = ""
    outcome = "invalid"
    try:
        body = await read_body(request, GrantBody)
        prefix = body.prefix
        grant_desc = f"{body.identity}:{prefix}"
        identity = await ManagerIdentity.objects.filter(name=body.identity).first()
        if identity is None:
            outcome = "not_found"
            raise HTTPException(404, "Identity not found")
        can_publish, can_subscribe = body.publish, body.subscribe
    except HTTPException, ValidationError, ValidationErrors:
        await _audit(
            request, caller, action="admin_grant", outcome=outcome, subject=grant_desc
        )
        raise
    # Idempotent upsert on the (identity_id, prefix) unique key, done atomically
    # in the DB with ON CONFLICT DO UPDATE. A hand-rolled first()-then-insert had
    # a TOCTOU window where a concurrent double-POST raced the insert into a
    # unique violation → 500; this single statement can never violate the
    # constraint, so it is race-free by construction.
    await get_db().execute(
        "INSERT INTO hm_grants "
        "(identity_id, prefix, can_publish, can_subscribe, granted_by, "
        " created_at, updated_at) "
        "VALUES ($1, $2, $3, $4, $5, now(), now()) "
        "ON CONFLICT (identity_id, prefix) DO UPDATE SET "
        "  can_publish = EXCLUDED.can_publish, "
        "  can_subscribe = EXCLUDED.can_subscribe, "
        "  granted_by = EXCLUDED.granted_by, "
        "  updated_at = now()",
        identity.id,
        prefix,
        can_publish,
        can_subscribe,
        caller.name,
    )
    _auth.invalidate(identity.id)
    await _audit(
        request, caller, action="admin_grant", outcome="ok", subject=grant_desc
    )
    return Response.json(
        {
            "identity": identity.name,
            "prefix": prefix,
            "publish": can_publish,
            "subscribe": can_subscribe,
        }
    )


@app.get("/v1/admin/grants")
async def review_grants(request):
    caller = await _gate(request, action="admin_review", scope=SCOPE_ADMIN)
    grants = await TopicGrant.objects.all()
    identities = (
        {
            i.id: i.name
            for i in await ManagerIdentity.objects.filter(
                id__in=[g.identity_id for g in grants]
            ).all()
        }
        if grants
        else {}
    )
    await _audit(request, caller, action="admin_review", outcome="ok")
    return Response.json(
        {
            "grants": [
                {
                    "identity": identities.get(g.identity_id, "?"),
                    "prefix": g.prefix,
                    "publish": g.can_publish,
                    "subscribe": g.can_subscribe,
                    "granted_by": g.granted_by,
                }
                for g in grants
            ]
        }
    )


# The access trail (admin scope): who published/subscribed/administered what,
# and how they authenticated. Buffered rows are written before the read.
_auth.mount_access_log_query(
    app,
    path="/v1/audit",
    scope=SCOPE_ADMIN,
    filters=("identity", "action", "outcome"),
    columns=("subject",),
)


# ---------------------------------------------------------------------------
# Lifecycle: channel layer, mTLS terminator, ledger retention
# ---------------------------------------------------------------------------


# Highest ledger id that has been trimmed from the ledger: a subscriber
# replaying from below this floor missed events the ledger can no longer supply,
# so it is told to full-resync (see the reset signal in replay) instead of
# silently getting a short, gap-containing replay. This is a per-replica cache of
# the authoritative floor persisted in ``hm_retention_floor`` (see RetentionFloor):
# the sweep writes the trim boundary there, and every replica refreshes its cache
# from that single shared marker.
_retention_floor = 0
# Guards the monotonic compare-and-set of the ``_retention_floor`` cache. The
# cache read-modify-write (``max``) is not atomic under free-threading: two
# concurrent refreshes straddling a persist could each read the old value and
# the higher one lose to the lower, dropping the cache below the DB floor — a
# below-floor replay in that window would then compute reset=False and serve a
# gap page. The DB stays authoritative (GREATEST on persist); this lock only
# keeps the in-process cache from moving backward.
_retention_floor_lock = threading.Lock()

# One retention DELETE never trims the whole aged backlog in a single long write
# transaction: a long DELETE holds a write lock and pins the xmin horizon (the
# self-inflicted case of the replay-ceiling bug), freezing the ceiling/floor for
# every subscriber while it runs. Trim in short, bounded chunks that each commit
# and release instead.
_RETENTION_DELETE_BATCH = 5000

#: Seconds between this replica's re-reads of the shared floor marker. The
#: sweep runs in ONE process per tick (a schedule), so every other replica
#: learns of its trim from the marker: here, at least this often, and on
#: every replay, read after the page (``replay_events``).
FLOOR_REFRESH_SECONDS = 30.0


async def _refresh_retention_floor() -> None:
    """Load the authoritative floor from the shared ``hm_retention_floor`` marker
    into this replica's cache (monotonic — the cache never moves backward).

    The floor lives in the DB, not in ``min(surviving id)``: a fresh, NEVER-
    trimmed ledger has no marker row, so its floor is 0 even when the first id
    was burned by a rolled-back insert (no spurious full-resync for after=0
    subscribers). Reading the shared marker is also what lets one replica pick up
    a DIFFERENT replica's trim under pg_fanout without running its own sweep."""
    global _retention_floor
    val = await get_db().query_val("SELECT floor FROM hm_retention_floor WHERE id = 1")
    if val is not None:
        floor = int(val)
        # Compare-and-set under the lock so a concurrent refresh can't lose this
        # update and pull the cache below the persisted floor (monotonic cache).
        with _retention_floor_lock:
            if floor > _retention_floor:
                _retention_floor = floor


async def _current_retention_floor() -> int:
    """The floor as the shared marker states it now (this replica's cache
    refreshed first; never below what the cache already held)."""
    await _refresh_retention_floor()
    return _retention_floor


async def _persist_retention_floor(candidate: int) -> None:
    """Advance the shared floor marker to ``candidate`` (monotonic in the DB via
    GREATEST) and refresh this replica's cache. The upsert is atomic, so
    concurrent replicas racing the same boundary converge without a lost update."""
    await get_db().execute(
        "INSERT INTO hm_retention_floor (id, floor) VALUES (1, $1) "
        "ON CONFLICT (id) DO UPDATE "
        "SET floor = GREATEST(hm_retention_floor.floor, EXCLUDED.floor)",
        candidate,
    )
    await _refresh_retention_floor()


_SEQUENCE_HIGH_WATER_SQL = (
    "SELECT COALESCE("
    "  pg_sequence_last_value(pg_get_serial_sequence('hm_events', 'id')),"
    "  0)"
)


async def _emptied_ledger_high_water() -> int:
    """The id sequence's high-water mark when the ledger holds no row, else 0.

    With no row left, every id at or below it was trimmed or burned, so it is
    a floor no live event sits under -- read under the publish gate. A publish
    draws its id from the sequence at INSERT and is visible only at COMMIT, so
    outside the gate an in-flight publish (or one that inserts between the
    count and the sequence read) reads as an empty ledger whose high water is
    that publish's own id: the floor would land on a live, never-trimmed
    event, and every replay from below it would skip that event as a reset.
    Holding the gate, no publish is mid-flight: each assigned id is committed
    (the ledger is not empty) or rolled back (burned)."""
    db = get_db()
    async with db.transaction():
        await locked_key(db, HM_GATE_NAMESPACE)
        if await ChangeEvent.objects.count() != 0:
            return 0
        return int(await db.query_val(_SEQUENCE_HIGH_WATER_SQL) or 0)


async def retention_sweep() -> None:
    """Trim ledger rows past the retention window and advance the replay floor.

    Trim by ID BOUNDARY, not by created_at: delete every row at or below the
    highest id whose row aged past the window, then derive the floor from THAT
    boundary. A contiguous id-prefix delete keeps the surviving set gap-free at
    the low end, so the floor is exact — a created_at/id inversion can no longer
    delete a higher id while keeping a lower one (an unreported gap served as
    reset=False), and the floor is never `min(surviving id) - 1` (which turned a
    burned first id into a spurious reset)."""
    cutoff = utc_now() - timedelta(days=_config.retention_days)
    db = get_db()
    boundary = await db.query_val(
        "SELECT max(id) FROM hm_events WHERE created_at < $1", cutoff
    )
    if boundary is None:
        # Nothing aged past the window: no trim, floor unchanged. (Still cheap to
        # re-read the shared marker so a peer's trim propagates promptly.)
        await _refresh_retention_floor()
        # Crash recovery: a prior sweep may have drained the ledger to empty and
        # died before anchoring the high-water floor. The persist is monotonic
        # (GREATEST), so re-anchoring here is idempotent and only ever raises
        # the floor to where that sweep would have put it.
        high_water = await _emptied_ledger_high_water()
        if high_water:
            await _persist_retention_floor(high_water)
        return
    boundary = int(boundary)
    # Persist the floor BEFORE deleting: a floor at the boundary while boundary
    # rows still survive only over-triggers reset=True (a harmless extra
    # resync), whereas deleting first would leave a crash window where trimmed
    # events sit above a stale floor and a replay serves an unreported gap as
    # reset=False.
    await _persist_retention_floor(boundary)
    deleted = 0
    while True:
        n = await db.execute(
            "DELETE FROM hm_events WHERE id IN "
            "(SELECT id FROM hm_events WHERE id <= $1 ORDER BY id LIMIT $2)",
            boundary,
            _RETENTION_DELETE_BATCH,
        )
        deleted += n
        if n < _RETENTION_DELETE_BATCH:
            break
    # Preserve the emptied-ledger high-water behavior: if the sweep drained the
    # ledger to empty, a top id burned by a rolled-back insert sits above the
    # boundary; anchor the floor at the id sequence's high-water mark so a
    # below-floor position still resets instead of reading an empty page as
    # "caught up".
    candidate = max(boundary, await _emptied_ledger_high_water())
    if candidate > boundary:
        await _persist_retention_floor(candidate)
    if deleted:
        logger.info(
            "Ledger retention: trimmed {n} events; replay floor now {f}",
            n=deleted,
            f=_retention_floor,
        )


# The retention sweep trims the durable ledger, so it only runs in ledger mode —
# the default tiers keep no durable log to trim (the ring self-bounds). It is a
# schedule on this job queue, fired once per tick across every replica
# (readiness under the queue's name, and its halves as
# ``hypermanager.maintenance.workers`` / ``.housekeeping``: a stopped
# housekeeping thread -- the ledger is never trimmed again -- and dead
# workers -- a fired trim never runs -- read apart); each replica re-reads the floor it raised
# on the queue's idle workers, so a replica that did not run the tick still
# honours the trim.
_maintenance = JobQueue(app.db, name="hypermanager.maintenance", workers=1)
if _LEDGER_MODE:
    _maintenance.schedule(
        retention_sweep,
        every_seconds=_config.retention_sweep_interval_seconds,
        name="hypermanager.retention_sweep",
    )
    _maintenance.on_idle(
        "hypermanager.retention_floor_refresh",
        _refresh_retention_floor,
        every_seconds=FLOOR_REFRESH_SECONDS,
    )
    _maintenance.install(app)

#: The channel layer: PostgreSQL LISTEN/NOTIFY across replicas when
#: pg_fanout is on, else in this process. Installed (connected at startup,
#: released at shutdown, reported as the platform's `channel_layer`
#: readiness: a dropped LISTEN connection is not ready until it has
#: reconnected and LISTENed every channel again).
_layer: ChannelLayer = (
    PgChannelLayer(database_url=DATABASE_URL)
    if _config.pg_fanout
    else InMemoryChannelLayer()
)
_layer.install(app)

# One call wires the in-process mTLS terminator into the app lifecycle: it
# registers the on_startup that builds the terminator against the app's ACTUAL
# bound plaintext port (so the port can never desync), the on_shutdown that stops
# it, and the readiness check that fails on a dead front door. mTLS stays disabled
# (the handle's ``terminator`` is None) whenever listen_port or cert_file is unset.
_installed_mtls = MTLSTerminator.install(
    app,
    listen_port=_config.mtls_listen_port,
    cert_file=_config.mtls_cert_file,
    key_file=_config.mtls_key_file,
    ca_file=_config.mtls_ca_file,
    listen_host="127.0.0.1" if _DEBUG else "0.0.0.0",
    max_connections=_config.mtls_max_connections,
    idle_timeout_seconds=_config.mtls_idle_timeout_seconds,
)


@app.on_startup
async def _startup():
    # The retention floor is ledger-only. The default tiers keep no durable
    # log, so there is no floor to load.
    if _LEDGER_MODE:
        await _refresh_retention_floor()


# ---------------------------------------------------------------------------
# Admin panel + health + docs
# ---------------------------------------------------------------------------

admin = HyperAdmin(
    app,
    prefix="/admin",
    title="HyperManager Admin",
    # require_setting (not get_setting): the admin panel must never sign its
    # session cookies with the auto-generated per-process ADMIN_SECRET default.
    secret_key=require_setting("ADMIN_SECRET", min_length=32),
)
admin.register(
    ChangeEvent,
    list_display=["id", "created_at", "producer", "subject", "kind"],
    search_fields=["subject", "producer"],
    ordering="-id",
)
admin.register(
    ManagerIdentity,
    list_display=["id", "name", "scopes", "is_active", "key_prefix", "created_at"],
    search_fields=["name"],
)
admin.register(
    TopicGrant,
    list_display=[
        "id",
        "identity_id",
        "prefix",
        "can_publish",
        "can_subscribe",
        "granted_by",
    ],
)
admin.register(
    AccessLog,
    list_display=[
        "id",
        "created_at",
        "identity",
        "action",
        "outcome",
        "subject",
        "auth_method",
    ],
    search_fields=["identity", "action", "subject"],
    ordering="-id",
)

# Readiness: the mTLS front-door probe is registered by MTLSTerminator.install
# above (name "mtls_terminator"); the maintenance queue's by its install()
# (ledger mode only — the default tiers run none); the channel layer's
# (`channel_layer`) by its install().

app.mount_health()
mount_docs(app)

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("hypermanager").port
    app.run(host="127.0.0.1", port=port)
