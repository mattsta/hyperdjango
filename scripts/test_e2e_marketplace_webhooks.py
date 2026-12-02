#!/usr/bin/env python3
# hyper-test: e2e
"""The Marketplace's batch completion callbacks end to end: the platform's webhooks, org-owned.

One fresh database (``hyper setup --drop --seed``), one native server
(``AppRunner``) allowed to send to a loopback receiver (the development
target settings), a receiver on loopback, and the claims:

  - endpoints are the organization's own, through the platform's verbs on
    the marketplace's routes: an owner lists the marketplace's three event
    types, registers an endpoint (the signing secret shown once), is refused
    an event the marketplace does not announce (400) and a private target
    (400, a generic detail — no probe of internal name resolution); another
    organization sees none of them and cannot pause or delete one (404);
  - a batch whose last item completes over HTTP is announced ONCE, by the
    server's own webhook queue, as ``batch.completed``: the receiver verifies
    the signature with ``WebhookVerifier`` and the secret it was given, the
    event id is ``{job}.settled``, the body names the job and its counts; a
    replayed trailer announces nothing more;
  - the settling transaction announces in process too — the expiry job at
    the window's end settles a job ``completed_partial`` (one item completed,
    one expired) and another ``failed`` (its one item expired), each
    delivered to the subscribed endpoint; a receiver answering 503 is
    retried: the first attempt is recorded as an HTTP error, nothing is due
    until the backoff passes on the platform clock (moved, never slept on),
    and the second attempt is delivered — both verify, same event id,
    attempts 1 and 2;
  - the race for the announcement: a job's two items completing at once,
    both settling transactions in flight behind a held lock on the job row
    (each racer reports its locking statement sent and the lock manager
    shows it behind the holder), several rounds, each writes exactly one
    delivery for the job;
  - pausing and removing an endpoint through the routes.

Peak RSS from the run JSON: about 400 MB (this process, the setup subprocess
and the native server; every body is a few hundred bytes).

Usage:
    uv run hyper-test e2e_marketplace_webhooks
"""

import asyncio
import os
import sys
import time as time_mod
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import bearer, is_unified, mint_key, sign_in  # noqa: E402
from _marketplace_race import Writer, start_behind  # noqa: E402
from e2e_helper import (  # noqa: E402
    TEST_PORTS,
    AppRunner,
    E2EResponse,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    JSONObject,
    arr,
    field,
    obj,
    objs,
)
from hyperdjango.testkit.webhook_receiver import (  # noqa: E402
    LOOPBACK_NETWORK,
    Received,
    Receiver,
)
from hyperdjango.webhooks import (  # noqa: E402
    ATTEMPT_HEADER,
    EVENT_ID_HEADER,
    SIGNATURE_HEADER,
    AttemptOutcome,
    DeliveryState,
    VerifiedWebhook,
    WebhookDelivery,
    WebhookSignatureError,
    WebhookVerifier,
    attempts_for,
    install_webhooks,
    run_due,
)
from services.marketplace.batch import ExpiryRun, expire_due_items  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    BatchJob,
    BatchJobItem,
    InferenceRequest,
    UsageSource,
)
from services.marketplace.notifications import settled_event_id  # noqa: E402
from services.marketplace.traffic import (  # noqa: E402
    Ingested,
    UsageReport,
    ingest_usage,
)

PORT = TEST_PORTS["marketplace_webhooks"]
RECEIVER_PORT = TEST_PORTS["marketplace_webhooks_receiver"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

# The settlements this file runs in process announce through the outbox on a
# queue of this file's, never started: its attempts are made by run_due()
# here, under the moved clock. The server's queue has another name, so its
# workers never claim these.
install_webhooks(JobQueue(Database(DB_URL), name="marketplace.webhooks.e2e"))

MISTRAL = "mistralai/mistral-large"

# timing-window: the longest the server's webhook queue may take to claim
# a delivery task and make its attempt; the wait ends at the first request
# the receiver records.
DELIVERY_WAIT_SECONDS = 30.0

# timing-window: the longest a racing writer may take to report its locking
# statement sent and show behind the job lock the holder keeps; the wait
# ends as soon as both have, and the bound exists only so a harness defect
# fails with each racer's trail instead of hanging.
LOCK_WAIT_SECONDS = 10.0

RACE_ROUNDS = 3


# ── Helpers ──────────────────────────────────────────────────────────────────


def _submit(base: str, key: str, prefix: str, count: int) -> JSONObject:
    r = Session(base).post(
        "/api/v1/batches",
        {
            "model": MISTRAL,
            "items": [
                {
                    "custom_id": f"{prefix}-{i}",
                    "tokens_in": 1_000,
                    "max_tokens_out": 200,
                }
                for i in range(count)
            ],
        },
        headers=bearer(key),
    )
    check(f"batch {prefix} is submitted (201)", r.status == 201, r.body[:300])
    return r.expect(201)


def _item_uid(job: JSONObject, index: int) -> str:
    return field(job, f"items.{index}.request_id", str)


def _trailer(router: Session, uid: str) -> E2EResponse:
    return router.post(
        f"/api/v1/requests/{uid}/usage",
        {
            "source": "stream_trailer",
            "metrics": {"tokens_in": 1_000, "tokens_out": 200},
            "facts": {"finish_reason": "stop"},
        },
    )


def _verify(secret: str, got: Received) -> VerifiedWebhook | None:
    try:
        return WebhookVerifier(secrets=(secret,)).verify(
            got.body, got.headers.get(SIGNATURE_HEADER.lower(), "")
        )
    except WebhookSignatureError:
        return None


def _deliveries_settled(w: World) -> list[JSONObject]:
    """umbrella's endpoint's deliveries once none is mid-attempt (``sending``),
    bounded by the same window as the delivery itself."""
    deadline = time_mod.monotonic() + DELIVERY_WAIT_SECONDS
    while True:
        deliveries = objs(
            w.uma.get(f"/api/webhooks/{w.umbrella_endpoint}/deliveries").expect(200),
            "deliveries",
        )
        sending = any(field(d, "state", str) == "sending" for d in deliveries)
        if not sending or time_mod.monotonic() >= deadline:
            return deliveries
        time_mod.sleep(0.05)


def _wait_received(receiver: Receiver, path: str, count: int) -> list[Received]:
    deadline = time_mod.monotonic() + DELIVERY_WAIT_SECONDS
    while len(receiver.at(path)) < count and time_mod.monotonic() < deadline:
        time_mod.sleep(0.05)
    return receiver.at(path)


@dataclass(slots=True)
class World:
    base: str
    uma: Session
    cara: Session
    rudy: Session
    uma_key: str
    cara_key: str
    umbrella_secret: str = ""
    umbrella_endpoint: int = 0
    initech_secret: str = ""
    initech_endpoint: int = 0


# ── Endpoints ────────────────────────────────────────────────────────────────


def endpoints_tour(w: World, receiver: Receiver) -> None:
    print("\n── the organization's endpoints ──")
    listed = w.uma.get("/api/webhooks").expect(200)
    check(
        "an owner lists the marketplace's event types (a batch's settlement, "
        "each state an issue enters, a statement issued, a spot tick refused, "
        "a spot ask moved, a resting bid moved, a market watch fired) and no "
        "endpoint yet",
        sorted(field(e, "name", str) for e in objs(listed, "events"))
        == [
            "batch.completed",
            "batch.completed_partial",
            "batch.failed",
            "book.own_order",
            "book.watch",
            "issue.accepted",
            "issue.answered",
            "issue.escalated",
            "issue.open",
            "issue.rejected",
            "issue.withdrawn",
            "spot.price_moved",
            "spot.tick_refused",
            "statement.issued",
        ]
        and arr(listed, "endpoints") == [],
        str(listed),
    )
    r = w.uma.post(
        "/api/webhooks",
        {"url": receiver.url("/umbrella"), "event_types": ["invoice.paid"]},
    )
    check(
        "an event the marketplace does not announce is 400",
        is_unified(r, 400),
        r.body[:200],
    )
    r = w.uma.post("/api/webhooks", {"url": "http://10.1.2.3/hook"})
    check(
        "a private target is 400, with the generic detail (no probe of what "
        "the host resolved to)",
        is_unified(r, 400) and "10.1.2.3" not in r.body,
        r.body[:200],
    )
    r = w.uma.post("/api/webhooks", {"url": receiver.url("/umbrella")})
    body = r.expect(201)
    w.umbrella_secret = field(body, "secret", str)
    w.umbrella_endpoint = field(body, "id", int)
    check(
        "umbrella registers an endpoint for every event (201) and is shown its "
        "signing secret",
        w.umbrella_secret.startswith("whsec_"),
        r.body[:300],
    )
    rotated = w.uma.post(f"/api/webhooks/{w.umbrella_endpoint}/rotate", {})
    check(
        "the answers that carry a signing secret — the registration and a "
        "rotation — are never stored by a cache (Cache-Control: no-store)",
        "no-store" in r.headers.get("cache-control", "")
        and rotated.status == 200
        and "no-store" in rotated.headers.get("cache-control", "")
        and field(rotated.expect(200), "secret", str).startswith("whsec_"),
        f"{r.headers.get('cache-control')!r} {rotated.status} "
        f"{rotated.headers.get('cache-control')!r}",
    )
    # The rotation's overlap keeps the first secret signing beside the new
    # one, so the checks below verify with the first.
    r = w.cara.post(
        "/api/webhooks",
        {
            "url": receiver.url("/initech"),
            "event_types": ["batch.completed_partial", "batch.failed"],
        },
    )
    check(
        "initech registers an endpoint for two events (201)",
        r.status == 201,
        r.body[:300],
    )
    body = r.expect(201)
    w.initech_secret = field(body, "secret", str)
    w.initech_endpoint = field(body, "id", int)
    theirs = objs(w.cara.get("/api/webhooks").expect(200), "endpoints")
    check(
        "an organization sees only its own endpoints",
        [field(e, "id", int) for e in theirs] == [w.initech_endpoint],
        str(theirs),
    )
    r = w.cara.post(f"/api/webhooks/{w.umbrella_endpoint}/active", {"active": False})
    check(
        "another organization cannot pause an endpoint (404)",
        is_unified(r, 404),
        r.body[:200],
    )
    r = w.cara.delete(f"/api/webhooks/{w.umbrella_endpoint}")
    check("nor delete one (404)", is_unified(r, 404), r.body[:200])


# ── Completed over HTTP, delivered by the server ─────────────────────────────


def completed_tour(w: World, receiver: Receiver) -> None:
    print("\n── a batch completed over HTTP, announced by the server ──")
    job = _submit(w.base, w.uma_key, "done", 2)
    r = _trailer(w.rudy, _item_uid(job, 0))
    check("the first item completes (201)", r.status == 201, r.body[:200])
    check(
        "a job with an item still pending announces nothing",
        receiver.at("/umbrella") == [],
    )
    r = _trailer(w.rudy, _item_uid(job, 1))
    check("the last item completes (201)", r.status == 201, r.body[:200])
    got = _wait_received(receiver, "/umbrella", 1)
    hook = _verify(w.umbrella_secret, got[0]) if got else None
    check(
        "the server's own queue delivers one request, and the receiver's "
        "WebhookVerifier accepts its signature with the secret it was given",
        len(got) == 1 and hook is not None,
        f"{len(got)} {got[:1]}",
    )
    if hook is None:
        return
    data = hook.data
    job_id = field(job, "id", str)
    check(
        "the event is batch.completed under {job}.settled, naming the job and "
        "its counts",
        hook.event_type == "batch.completed"
        and hook.event_id == settled_event_id(job_id)
        and got[0].headers.get(EVENT_ID_HEADER.lower()) == hook.event_id
        and field(data, "job_id", str) == job_id
        and field(data, "state", str) == "completed"
        and obj(data, "counts") == {"pending": 0, "completed": 2, "expired": 0},
        f"{hook.event_type} {hook.event_id} {data}",
    )
    r = _trailer(w.rudy, _item_uid(job, 1))
    # The receiver records a request when it ARRIVES; the server marks the
    # delivery delivered only after it has read the receiver's answer and
    # committed. Read the row once the attempt has finished, not the moment
    # the receiver saw it.
    deliveries = _deliveries_settled(w)
    check(
        "a replayed trailer is the record already taken (200, not a new 201) "
        "and announces nothing more: one delivery, delivered",
        r.status == 200
        and len(deliveries) == 1
        and field(deliveries[0], "state", str) == "delivered",
        str(deliveries),
    )


# ── Settled in process: partial, failed, and a retried 5xx ───────────────────


async def _expire_job(db: Database, uid: str) -> ExpiryRun:
    job = await BatchJob.objects.using(db).filter(uid=uid).first()
    return await expire_due_items(db=db, at=job.due_by)


async def _settle_in_process(
    w: World, receiver: Receiver, partial: JSONObject, failed: JSONObject
) -> None:
    partial_id = field(partial, "id", str)
    failed_id = field(failed, "id", str)
    db = Database(DB_URL, max_size=2)
    await db.connect()
    set_db(db)
    try:
        receiver.script("/initech", 503)
        await _expire_job(db, partial_id)
        with (
            override_setting("WEBHOOK_ALLOW_HTTP", True),
            override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", [LOOPBACK_NETWORK]),
        ):
            first = await run_due()
            row = (
                await WebhookDelivery.objects.using(db)
                .filter(event_id=settled_event_id(partial_id))
                .first()
            )
            state = None if row is None else row.state
            early = await run_due()
            with shifted_wall_clock() as clock:
                # Past the first retry's backoff (drawn from 15–30 s).
                clock.advance(timedelta(minutes=5))
                late = await run_due()
            delivered = (
                await WebhookDelivery.objects.using(db)
                .filter(event_id=settled_event_id(partial_id))
                .first()
            )
            tries = (
                []
                if delivered is None
                else await attempts_for(delivered.id, owner=None)
            )
            await _expire_job(db, failed_id)
            failed_sent = await run_due()
    finally:
        await db.disconnect()
    got = receiver.at("/initech")
    partial_hooks = [
        _verify(w.initech_secret, g)
        for g in got
        if g.headers.get(EVENT_ID_HEADER.lower()) == settled_event_id(partial_id)
    ]
    check(
        "the expiry job settles the job completed_partial and announces it in "
        "its transaction; the receiver's 503 is recorded as an HTTP error and "
        "the delivery waits to retry",
        first == 1 and state is DeliveryState.RETRYING,
        f"first {first} state {state}",
    )
    check(
        "nothing is due before the backoff passes on the platform clock; "
        "after it the second attempt is delivered",
        early == 0
        and late == 1
        and delivered is not None
        and delivered.state is DeliveryState.DELIVERED,
        f"early {early} late {late} {None if delivered is None else delivered.state}",
    )
    check(
        "the attempts are an HTTP error (503) then a success",
        [t.outcome for t in tries]
        == [AttemptOutcome.HTTP_ERROR, AttemptOutcome.SUCCESS]
        and tries[0].status_code == 503,
        str([(t.outcome, t.status_code) for t in tries]),
    )
    check(
        "both requests verify, carry the same event id, are attempts 1 and 2 "
        "of batch.completed_partial",
        len(partial_hooks) == 2
        and all(
            h is not None and h.event_type == "batch.completed_partial"
            for h in partial_hooks
        )
        and [
            g.headers.get(ATTEMPT_HEADER.lower())
            for g in got
            if g.headers.get(EVENT_ID_HEADER.lower()) == settled_event_id(partial_id)
        ]
        == ["1", "2"],
        str([(g.path, g.headers.get(ATTEMPT_HEADER.lower())) for g in got]),
    )
    failed_hooks = [
        _verify(w.initech_secret, g)
        for g in got
        if g.headers.get(EVENT_ID_HEADER.lower()) == settled_event_id(failed_id)
    ]
    check(
        "a job whose one item expired is announced batch.failed, delivered once",
        failed_sent == 1
        and len(failed_hooks) == 1
        and failed_hooks[0] is not None
        and failed_hooks[0].event_type == "batch.failed"
        and obj(failed_hooks[0].data, "counts")
        == {"pending": 0, "completed": 0, "expired": 1},
        str(failed_hooks),
    )


def in_process_tour(w: World, receiver: Receiver) -> None:
    print("\n── settled in process: partial, failed, a retried 503 ──")
    partial = _submit(w.base, w.cara_key, "partial", 2)
    r = _trailer(w.rudy, _item_uid(partial, 0))
    check("one item of the partial job completes (201)", r.status == 201, r.body[:200])
    failed = _submit(w.base, w.cara_key, "failed", 1)
    asyncio.run(_settle_in_process(w, receiver, partial, failed))


# ── The race for the announcement ────────────────────────────────────────────


async def _no_enqueue(_request_id: int) -> None:
    """The racers' usage is not rated here; the announcement is the claim."""
    return None


async def _race_round(db: Database, locker: Database, job_uid: str) -> str:
    job = await BatchJob.objects.using(db).filter(uid=job_uid).first()
    items = await BatchJobItem.objects.using(db).filter(job_id=job.id).all()
    requests = (
        await InferenceRequest.objects.using(db)
        .filter(id__in=[i.request_id for i in items])
        .order_by("id")
        .all()
    )

    def trailer(uid: str):
        async def work() -> Ingested:
            return await ingest_usage(
                uid,
                UsageReport(
                    UsageSource.STREAM_TRAILER,
                    {"tokens_in": 1_000, "tokens_out": 200},
                    {"finish_reason": "stop"},
                ),
                enqueue_rating=_no_enqueue,
                db=db,
            )

        return work

    async with locker.transaction():
        holder = await locker.query_val("SELECT pg_backend_pid()")
        await (
            BatchJob.objects.using(locker).filter(id=job.id).select_for_update().first()
        )
        writers = [
            Writer(trailer(r.uid), db, f"item {n}") for n, r in enumerate(requests)
        ]
        overlap = await start_behind(
            locker, holder, writers, timeout_s=LOCK_WAIT_SECONDS
        )
    for writer in writers:
        await writer.joined()
    deliveries = (
        await WebhookDelivery.objects.using(db)
        .filter(event_id=settled_event_id(job_uid))
        .count()
    )
    errors = [w.error for w in writers if w.error is not None]
    if overlap.overlapped and not errors and deliveries == 1:
        return ""
    return (
        f"{job_uid}: overlapped={overlap.overlapped} ({overlap.diagnosis}) "
        f"errors {errors!r} deliveries {deliveries}"
    )


async def _race(jobs: list[str]) -> list[str]:
    db = Database(DB_URL, max_size=4)
    locker = Database(DB_URL, max_size=2)
    await db.connect()
    await locker.connect()
    try:
        return [await _race_round(db, locker, uid) for uid in jobs]
    finally:
        await locker.disconnect()
        await db.disconnect()


def race_tour(w: World) -> None:
    print("\n── the race: a job's two last items completing at once ──")
    jobs = [
        field(_submit(w.base, w.uma_key, f"race{i}", 2), "id", str)
        for i in range(RACE_ROUNDS)
    ]
    failures = [f for f in asyncio.run(_race(jobs)) if f]
    check(
        f"two items settling one job at once, both in flight behind the job's "
        f"lock ({RACE_ROUNDS} rounds): exactly one delivery each round",
        failures == [],
        "; ".join(failures),
    )


# ── Pausing and removing ─────────────────────────────────────────────────────


def lifecycle_tour(w: World) -> None:
    print("\n── pausing and removing an endpoint ──")
    r = w.uma.post(f"/api/webhooks/{w.umbrella_endpoint}/active", {"active": False})
    listed = objs(w.uma.get("/api/webhooks").expect(200), "endpoints")
    check(
        "the owner pauses its endpoint",
        r.status == 200
        and len(listed) == 1
        and field(listed[0], "active", bool) is False,
        f"{r.status} {listed}",
    )
    r = w.uma.post(f"/api/webhooks/{w.umbrella_endpoint}/rotate", {})
    check(
        "and rotates its secret",
        field(r.expect(200), "secret", str).startswith("whsec_"),
        r.body[:200],
    )
    r = w.uma.delete(f"/api/webhooks/{w.umbrella_endpoint}")
    check(
        "and removes it",
        r.status == 200
        and arr(w.uma.get("/api/webhooks").expect(200), "endpoints") == [],
        r.body[:200],
    )


def main() -> bool:
    print("=" * 64)
    print("marketplace — batch completion webhooks, org-owned endpoints")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    server_env = {
        **env,
        # Development target settings: the receiver is on loopback.
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
    }
    receiver = Receiver(RECEIVER_PORT)
    receiver.start()
    try:
        with AppRunner(
            APP, port=PORT, readiness_path="/health", env=server_env
        ) as runner:
            uma = sign_in(runner.url(), "uma")
            cara = sign_in(runner.url(), "cara")
            w = World(
                base=runner.url(),
                uma=uma,
                cara=cara,
                rudy=sign_in(runner.url(), "rudy"),
                uma_key=mint_key(uma, "umbrella", "hooks"),
                cara_key=mint_key(cara, "initech", "hooks"),
            )
            endpoints_tour(w, receiver)
            completed_tour(w, receiver)
            in_process_tour(w, receiver)
            race_tour(w)
            lifecycle_tour(w)
    finally:
        receiver.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
