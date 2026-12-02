"""Outbound webhooks against a live database and a local receiver.

# hyper-test: db_isolated

What was missing: the platform had no way to tell another system that
something happened. Every service that needed one would have sent inline on
the request (lost when the receiver is down), retried in process memory (lost
on restart), signed however it liked or not at all, and fetched the receiver's
URL as given — the shape of a server-side request forgery.

What ``hyperdjango.webhooks`` does: endpoints an owner registers (URL,
encrypted secret with rotation, event-type filter, active flag); an outbox of
one delivery per (endpoint, event id) written in the caller's transaction
with a job per delivery; attempts under a lease, retried with
jittered exponential backoff up to a bound and then dead-lettered; an
operator redeliver verb; signed requests; target checks at registration and
at every send, with the send connecting to the address it judged; 410 Gone
disabling the endpoint.

What this proves, against a live database and an asyncio receiver on
loopback (let through by the development allowlist):

* registration refuses internal and malformed targets by name, the secret is
  ciphertext in its column and absent from ``to_dict()``, and an owner's
  endpoint count is bounded;
* ``emit`` rides the caller's transaction (a rollback leaves no delivery and
  no task) — also one open on another ``Database`` handle passed as ``db=``,
  whose attempt job rides THAT handle's transaction (``using=``) when the
  flow's innermost block is on another handle — the event id is the
  idempotency key, and an event nobody subscribed to writes nothing;
* ``install_webhooks`` returns its delivery job class (``AttemptDelivery``);
* a delivery arrives signed — the receiver's ``WebhookVerifier`` accepts it
  and the verified event is the one emitted — with the event id header;
* failures back off by the platform clock (moved with ``shifted_wall_clock``,
  never slept), each retry is a job deferred by the backoff, the
  last allowed failure is a dead letter, and ``redeliver`` sends it again;
* ``410 Gone`` disables the endpoint and cancels its pending deliveries;
* a secret rotation signs with both secrets for the overlap and with the new
  one after it;
* a name that resolved publicly at registration and to loopback at send (DNS
  rebinding, through the resolver seam) is refused at send, nothing reaches
  the receiver, and the delivery is dead; a name the seam maps to loopback
  under the allowlist is connected to at the judged address with the name in
  ``Host``;
* a receiver that never answers is a timeout; hostile responses (a huge
  header line, too many headers, a non-HTTP status line) are transport
  errors; a huge body is read only to its excerpt;
* two workers racing for one attempt send it once; a worker lost mid-send is
  replaced once its lease lapses; leases are judged on the database clock (a
  process clock moved 30 minutes ahead does not lapse one); a task whose
  attempt is held under a live lease defers to the lease's end;
* nothing stays ``sending``: an endpoint that cannot be read (its secret no
  longer decrypts) is an ``error`` attempt, retried; ``sweep_stuck`` puts a
  lapsed claim back and requeues a waiting row whose task was lost (the
  doctor names both until then), and the queue's idle workers run it;
* a task from before a cancel and redeliver does nothing to the new
  generation; two concurrent rotations keep both secrets; ``attempts_for``
  is owner-scoped; a target refused at send disables the endpoint; host
  names with an empty or over-long label and ports outside
  ``WEBHOOK_ALLOWED_PORTS`` are refusals;
* an owner cannot reach another owner's endpoint or delivery;
* the job queue's own workers deliver an emitted event end to end;
* ``hyper doctor`` reports the dead letters and a failing endpoint, and
  ``hyper webhooks dead-letters list|retry`` (the shape every platform
  dead-letter group has) lists and retries them; ``retry`` naming nothing is
  a usage error, ``--dry-run`` changes nothing; ``hyper webhooks redeliver``
  sends any finished delivery again and refuses an unknown id; the help
  names the state ``dead_lettered``, never "dead deliveries".

peak_rss_mb: ~350 with the three `hyper webhooks` subprocesses (the largest input is one 1 MiB response body, streamed and
discarded past a 512-byte excerpt)
"""

import asyncio
import contextlib
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta

from cryptography.fernet import InvalidToken

from hyperdjango.audit import SYSTEM_ACTOR, EntityRef
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.doctor._checks_database import check_db_connect
from hyperdjango.doctor._checks_security import check_encrypted_columns
from hyperdjango.doctor._checks_webhooks import (
    check_webhook_deliveries,
    check_webhook_target_policy,
)
from hyperdjango.doctor._registry import CheckResult, CheckStatus, DoctorContext
from hyperdjango.fields import reencrypt_stored
from hyperdjango.jobs import schema as jobs_schema
from hyperdjango.jobs.queue import JobQueue, job_name_of
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import (
    EVENT_ID_HEADER,
    SIGNATURE_HEADER,
    WEBHOOK_MODELS,
    AttemptOutcome,
    DeliveryState,
    EndpointSubscription,
    SweepResult,
    WebhookDeadLetters,
    WebhookDelivery,
    WebhookEndpoint,
    WebhookEndpointLimitError,
    WebhookEndpointNotFound,
    WebhookEvent,
    WebhookEventType,
    WebhookPayloadTooLarge,
    WebhookSignatureError,
    WebhookTargetRefused,
    WebhookVerifier,
    attempt_delivery,
    attempts_for,
    create_endpoint,
    delete_endpoint,
    deliveries_for,
    emit,
    emit_many,
    endpoint_subscriptions,
    endpoints_for,
    install_webhooks,
    redeliver,
    register_event_type,
    rotate_secret,
    run_due,
    set_endpoint_active,
    set_endpoint_filters,
    sweep_stuck,
)
from hyperdjango.webhooks_jobs import AttemptDelivery
from hyperdjango.where import BindValue

DB_URL = isolated_database_url()
EVENT = "test.happened"
OTHER_EVENT = "test.other"
#: The job class a delivery attempt is (its rows' jorb.job_name).
TASK_NAME = "hyperdjango.webhooks_jobs.AttemptDelivery"
QUEUE = "webhooks-test"
ALICE = EntityRef("org", 1)
BOB = EntityRef("org", 2)


# ── The local receiver ──────────────────────────────────────────────────────

type Script = Callable[[asyncio.StreamWriter], None]


def answer(status: int, body: bytes = b"ok") -> Script:
    def write(w: asyncio.StreamWriter) -> None:
        w.write(
            f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

    return write


def raw(data: bytes) -> Script:
    def write(w: asyncio.StreamWriter) -> None:
        w.write(data)

    return write


STALL: Script = raw(b"")


@dataclass
class Received:
    head: str
    headers: dict[str, str]
    body: bytes


@dataclass
class Receiver:
    scripts: list[Script] = field(default_factory=list)
    received: list[Received] = field(default_factory=list)
    port: int = 0
    server: asyncio.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()

    def url(self, path: str = "/hook", host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            head = await r.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
            body = await r.readexactly(int(headers.get("content-length", "0")))
            self.received.append(Received(lines[0], headers, body))
            script = self.scripts.pop(0) if self.scripts else answer(200)
            if script is STALL:
                await asyncio.sleep(3600)
            script(w)
            await w.drain()
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            # The client reads only an excerpt and hangs up; waiting for the
            # close collects the broken pipe that leaves on the stream, so it
            # is not reported as an exception nobody retrieved.
            w.close()
            with contextlib.suppress(ConnectionError):
                await w.wait_closed()


def fixed_resolver(answers: dict[str, list[Sequence[str]]]):
    """A resolver that answers each name with its next answer in turn (the
    last one repeats) — a name that changes its answer is a DNS rebinder."""

    async def resolve(host: str, port: int) -> Sequence[str]:
        queue = answers.get(host)
        if not queue:
            raise OSError(f"no such host {host}")
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return resolve


# ── Helpers ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CliRun:
    code: int
    out: str


async def hyper_cli(*args: str) -> CliRun:
    """``hyper webhooks --database <this file's database> <args>``, bounded."""
    proc = await asyncio.create_subprocess_exec(
        "uv",
        "run",
        "hyper",
        "webhooks",
        "--database",
        DB_URL,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=120.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return CliRun(code=-1, out="timed out")
    return CliRun(code=proc.returncode or 0, out=out.decode("utf-8", "replace"))


async def delivery(delivery_id: int) -> WebhookDelivery:
    found = await WebhookDelivery.objects.filter(id=delivery_id).first()
    assert found is not None
    return found


async def endpoint(endpoint_id: int) -> WebhookEndpoint:
    found = await WebhookEndpoint.objects.filter(id=endpoint_id).first()
    assert found is not None
    return found


async def task_rows(db: Database) -> int:
    return int(
        await db.query_val("SELECT count(*) FROM jorb WHERE job_name = $1", TASK_NAME)
    )


async def fresh_tables(db: Database) -> None:
    for model in reversed(WEBHOOK_MODELS):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    for model in WEBHOOK_MODELS:
        await create_table_for_model(model, db=db)
    await db.execute("DELETE FROM jorb")


# ── Cases ───────────────────────────────────────────────────────────────────


async def registration(db: Database, receiver: Receiver) -> None:
    refused = {}
    with (
        override_setting("WEBHOOK_ALLOW_HTTP", False),
        override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", []),
    ):
        for label, url in (
            ("plain http", receiver.url()),
            ("loopback", "https://127.0.0.1/in"),
            ("metadata", "https://169.254.169.254/latest/meta-data/"),
            ("private", "https://192.168.1.10/in"),
        ):
            try:
                await create_endpoint(ALICE, url)
                refused[label] = False
            except WebhookTargetRefused:
                refused[label] = True
    for label, ok in refused.items():
        check(f"registration refuses {label}", ok)

    created = await create_endpoint(
        ALICE, receiver.url(), event_types=[EVENT], description="main"
    )
    check("a secret is minted", created.secret.startswith("whsec_"))
    stored = await db.query_val(
        "SELECT secret FROM hyper_webhook_endpoints WHERE id = $1", created.endpoint.id
    )
    check("the secret column holds ciphertext", stored != created.secret and stored)
    check(
        "the secret is not in to_dict()",
        "secret" not in created.endpoint.to_dict()
        and "previous_secret" not in created.endpoint.to_dict(),
    )
    try:
        await create_endpoint(ALICE, receiver.url(), event_types=["never.declared"])
        undeclared = False
    except LookupError:
        undeclared = True
    check("an undeclared event type is refused", undeclared)
    with override_setting("WEBHOOK_MAX_ENDPOINTS_PER_OWNER", 1):
        try:
            await create_endpoint(ALICE, receiver.url())
            limited = False
        except WebhookEndpointLimitError:
            limited = True
    check("an owner's endpoint count is bounded", limited)
    await delete_endpoint(ALICE, created.endpoint.id)


async def transactions_and_idempotency(db: Database, receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url(), event_types=[EVENT])
    before = await task_rows(db)
    try:
        async with db.transaction():
            await emit(ALICE, EVENT, {"n": 1}, event_id="rolled-back")
            raise RuntimeError("roll it back")
    except RuntimeError:
        pass
    check(
        "a rolled-back emit leaves no delivery",
        await WebhookDelivery.objects.filter(event_id="rolled-back").count() == 0,
    )
    check("a rolled-back emit leaves no task", await task_rows(db) == before)

    async with db.transaction():
        first = await emit(ALICE, EVENT, {"n": 1}, event_id="evt-1")
    check("a committed emit writes one delivery", len(first.deliveries) == 1)
    check("and one task", await task_rows(db) == before + 1)
    again = await emit(ALICE, EVENT, {"n": 999}, event_id="evt-1")
    check(
        "the same event id again is a duplicate",
        again.deliveries == () and again.duplicates == (created.endpoint.id,),
    )
    check("a duplicate writes no task", await task_rows(db) == before + 1)
    other = await emit(ALICE, OTHER_EVENT, {"n": 1})
    check(
        "an event the endpoint did not subscribe to writes nothing",
        other.deliveries == (),
    )
    none = await emit(BOB, EVENT, {"n": 1})
    check("an owner with no endpoint gets nothing", none.deliveries == ())

    delivered = await run_due()
    check("the sweep made the one due attempt", delivered == 1)
    check("the receiver got one request", len(receiver.received) == 1)
    got = receiver.received[-1]
    hook = WebhookVerifier(secrets=(created.secret,)).verify(
        got.body, got.headers[SIGNATURE_HEADER.lower()]
    )
    check("the receiver verifies the signature", hook.event_id == "evt-1")
    check("the first emit's data is what was sent", hook.data == {"n": 1})
    check(
        "the event id header is the idempotency key",
        got.headers[EVENT_ID_HEADER.lower()] == "evt-1",
    )
    check("the request is a POST to the path", got.head.startswith("POST /hook "))
    row = await delivery(first.deliveries[0])
    check(
        "the delivery is delivered",
        row.state is DeliveryState.DELIVERED,
        str(row.state),
    )
    tries = await attempts_for(row.id, owner=ALICE)
    check(
        "one successful attempt is recorded, with the address it went to",
        len(tries) == 1
        and tries[0].outcome is AttemptOutcome.SUCCESS
        and tries[0].status_code == 200
        and tries[0].address == "127.0.0.1",
    )
    check(
        "the endpoint's last success is stamped",
        (await endpoint(created.endpoint.id)).last_success_at is not None,
    )
    stale = await attempt_delivery(row.id, 1, 0)
    check(
        "the queue's task for an attempt already made does nothing",
        stale["state"] == "skipped",
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def batch_emit(db: Database, receiver: Receiver) -> None:
    """emit_many: each event exactly as emit would deliver it, in one
    statement and one enqueue whatever the batch's size."""
    alice = await create_endpoint(ALICE, receiver.url(), event_types=[EVENT])
    bob = await create_endpoint(BOB, receiver.url(), event_types=[EVENT])
    before = await task_rows(db)
    try:
        async with db.transaction():
            await emit_many([WebhookEvent(ALICE, EVENT, {"n": 1}, "batch-rolled")])
            raise RuntimeError("roll it back")
    except RuntimeError:
        pass
    check(
        "a rolled-back batch leaves no delivery and no task",
        await WebhookDelivery.objects.filter(event_id="batch-rolled").count() == 0
        and await task_rows(db) == before,
    )
    async with db.transaction():
        got = await emit_many(
            [
                WebhookEvent(ALICE, EVENT, {"n": 1}, "batch-1"),
                WebhookEvent(BOB, EVENT, {"n": 2}, "batch-2"),
                WebhookEvent(ALICE, EVENT, {"n": 3}, "batch-1"),
                WebhookEvent(ALICE, OTHER_EVENT, {"n": 4}, "batch-3"),
            ]
        )
    check(
        "each event reaches its owner's endpoints, as emit would",
        len(got[0].deliveries) == 1
        and len(got[1].deliveries) == 1
        and got[3].deliveries == (),
        repr(got),
    )
    check(
        "the same owner and event id twice in one batch is one event: the "
        "second a duplicate of the first",
        got[2].deliveries == () and got[2].duplicates == (alice.endpoint.id,),
        repr(got[2]),
    )
    check("one task per new delivery", await task_rows(db) == before + 2)
    again = await emit_many([WebhookEvent(ALICE, EVENT, {"n": 9}, "batch-1")])
    check(
        "an event id an earlier emit wrote is a duplicate",
        again[0].deliveries == () and again[0].duplicates == (alice.endpoint.id,),
    )
    try:
        await emit_many(
            [
                WebhookEvent(ALICE, EVENT, {"n": 1}, "batch-refused"),
                WebhookEvent(ALICE, "never.declared", {}, "batch-undeclared"),
            ]
        )
        refused = False
    except LookupError:
        refused = True
    check(
        "one refused event writes nothing of the batch",
        refused
        and await WebhookDelivery.objects.filter(event_id="batch-refused").count() == 0,
    )
    statements: list[str] = []

    def count[T](
        execute: Callable[[str, Sequence[BindValue]], T],
        sql: str,
        params: Sequence[BindValue],
    ) -> T:
        statements.append(sql)
        return execute(sql, params)

    counts: list[int] = []
    for size in (1, 8):
        statements.clear()
        async with db.transaction():
            with db.execute_wrapper(count):
                await emit_many(
                    [
                        WebhookEvent(ALICE, EVENT, {"n": n}, f"batch-size-{size}-{n}")
                        for n in range(size)
                    ]
                )
        counts.append(len(statements))
    check(
        "a batch of eight costs the statements a batch of one does",
        counts[0] == counts[1],
        repr(counts),
    )
    delivered = await run_due()
    check("the batch's deliveries are sent", delivered == 2 + 1 + 8, f"{delivered}")
    await delete_endpoint(ALICE, alice.endpoint.id)
    await delete_endpoint(BOB, bob.endpoint.id)


async def retries_dead_letter_redeliver(db: Database, receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    receiver.scripts[:] = [answer(500), answer(503), answer(502)]
    with (
        override_setting("WEBHOOK_MAX_ATTEMPTS", 3),
        override_setting("WEBHOOK_RETRY_BASE_SECONDS", 60.0),
        shifted_wall_clock() as clock,
    ):
        emitted = await emit(ALICE, EVENT, {"n": 2})
        did = emitted.deliveries[0]
        tasks_before = await task_rows(db)
        at = utc_now()
        await run_due()
        row = await delivery(did)
        check("a 500 is retried", row.state is DeliveryState.RETRYING, str(row.state))
        wait = (row.next_attempt_at - at).total_seconds()
        check(
            "the first backoff is in [base, 1.5 * base)",
            59.0 <= wait < 91.0,
            f"{wait:.2f}",
        )
        check("the retry is a job", await task_rows(db) == tasks_before + 1)
        deferred = await db.query_val(
            "SELECT max(run_at) > now() + interval '20 seconds' "
            "FROM jorb WHERE job_name = $1",
            TASK_NAME,
        )
        check(
            "the retry task is deferred by the backoff on the database clock", deferred
        )
        check("nothing is due before the backoff ends", await run_due() == 0)
        clock.advance_past(row.next_attempt_at)
        check("it is due once the clock passes it", await run_due() == 1)
        row = await delivery(did)
        check("the second failure is retried", row.state is DeliveryState.RETRYING)
        first_wait = wait
        second_wait = (row.next_attempt_at - utc_now()).total_seconds()
        check(
            "the second backoff is longer",
            second_wait > 119.0 and second_wait > first_wait,
        )
        clock.advance_past(row.next_attempt_at)
        await run_due()
        row = await delivery(did)
        check(
            "the last allowed failure is a dead letter",
            row.state is DeliveryState.DEAD_LETTERED,
        )
        check(
            "its last error names the status",
            row.last_error == "HTTP 502" and row.last_status == 502,
        )
        dead = await WebhookDeadLetters(get_db(), ALICE).list()
        check("it is listed as a dead letter", [d.id for d in dead] == [did])
        check(
            "another owner's dead letters do not list it",
            await WebhookDeadLetters(get_db(), BOB).list() == [],
        )
        check("another owner cannot redeliver it", not await redeliver(did, owner=BOB))

        ctx = DoctorContext(database_url=DB_URL)
        report = {
            r.name: r for r in await asyncio.to_thread(check_webhook_deliveries, ctx)
        }
        check(
            "hyper doctor reports the dead letter",
            report["dead_letters"].status is CheckStatus.WARN
            and report["dead_letters"].metric_value == "1",
            report["dead_letters"].message,
        )
        with override_setting("WEBHOOK_FAILING_ENDPOINT_THRESHOLD", 3):
            failing = {
                r.name: r
                for r in await asyncio.to_thread(check_webhook_deliveries, ctx)
            }
        check(
            "hyper doctor reports the failing endpoint",
            failing["failing_endpoints"].status is CheckStatus.WARN,
            failing["failing_endpoints"].message,
        )

        listed = await hyper_cli("dead-letters", "list", "--json")
        check(
            "hyper webhooks dead-letters list lists it",
            listed.code == 0 and f'"id":{did},' in listed.out,
            listed.out[-300:],
        )
        unnamed = await hyper_cli("dead-letters", "retry")
        check(
            "hyper webhooks dead-letters retry naming nothing is a usage error",
            unnamed.code == 2 and "--all" in unnamed.out,
            unnamed.out[-300:],
        )
        dry = await hyper_cli("dead-letters", "retry", "--all", "--dry-run", "--json")
        check(
            "dead-letters retry --dry-run names it and changes nothing",
            dry.code == 0
            and f'"taken":[{did}]' in dry.out
            and (await delivery(did)).state is DeliveryState.DEAD_LETTERED,
            dry.out[-300:],
        )
        helped = await hyper_cli("dead-letters", "list", "--help")
        check(
            "hyper webhooks --help names the state as it is (dead_lettered), "
            "never 'dead deliveries'",
            helped.code == 0
            and "dead-lettered" in helped.out
            and "dead deliveries" not in helped.out
            and "dead webhook" not in helped.out,
            helped.out[-600:],
        )
        refused = await hyper_cli("redeliver", "987654321", "--send-queue", QUEUE)
        check(
            "hyper webhooks redeliver of an unknown id exits 1, naming it",
            refused.code == 1 and "987654321" in refused.out,
            refused.out[-300:],
        )
        check(
            "another owner's retry leaves it",
            (
                await WebhookDeadLetters(get_db(), BOB).retry(None, actor=SYSTEM_ACTOR)
            ).taken
            == (),
        )
        retried = await hyper_cli(
            "dead-letters", "retry", "--all", "--send-queue", QUEUE, "--json"
        )
        check(
            "hyper webhooks dead-letters retry --all puts it back",
            retried.code == 0 and f'"taken":[{did}]' in retried.out,
            retried.out[-300:],
        )
        row = await delivery(did)
        check(
            "a retried letter starts again from its first attempt",
            row.state is DeliveryState.QUEUED
            and row.attempts == 0
            and row.redeliveries == 1,
        )
        check("a pending delivery is not redelivered again", not await redeliver(did))
        await run_due()
        row = await delivery(did)
        check("the redelivery arrives", row.state is DeliveryState.DELIVERED)
        tries = await attempts_for(did, owner=ALICE)
        check(
            "every attempt is kept",
            sorted(t.outcome.value for t in tries)
            == ["http_error", "http_error", "http_error", "success"],
        )
        check(
            "a success resets the failure count",
            (await endpoint(created.endpoint.id)).consecutive_failures == 0,
        )
        check(
            "a delivered delivery is not a dead letter: a retry leaves it",
            (await WebhookDeadLetters(get_db()).retry([did], actor=SYSTEM_ACTOR)).taken
            == (),
        )
        not_dead = await hyper_cli(
            "dead-letters", "retry", str(did), "--send-queue", QUEUE
        )
        check(
            "dead-letters retry of a delivered id exits 1, naming it",
            not_dead.code == 1 and str(did) in not_dead.out,
            not_dead.out[-300:],
        )
        again = await hyper_cli("redeliver", str(did), "--send-queue", QUEUE)
        check(
            "hyper webhooks redeliver sends a DELIVERED delivery again",
            again.code == 0
            and (await delivery(did)).state is DeliveryState.QUEUED
            and (await delivery(did)).redeliveries == 2,
            again.out[-300:],
        )
        await run_due()
        check(
            "the second redelivery arrives",
            (await delivery(did)).state is DeliveryState.DELIVERED,
        )
    await delete_endpoint(ALICE, created.endpoint.id)


async def gone(receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    first = await emit(ALICE, EVENT, {"n": 3})
    second = await emit(ALICE, EVENT, {"n": 4})
    receiver.scripts[:] = [answer(410)]
    await attempt_delivery(first.deliveries[0], 1, 0)
    ep = await endpoint(created.endpoint.id)
    check(
        "410 disables the endpoint", not ep.is_active and ep.disabled_reason == "gone"
    )
    check(
        "the answered delivery is gone",
        (await delivery(first.deliveries[0])).state is DeliveryState.GONE,
    )
    check(
        "its other pending delivery is cancelled",
        (await delivery(second.deliveries[0])).state is DeliveryState.CANCELLED,
    )
    check(
        "a disabled endpoint gets no new deliveries",
        (await emit(ALICE, EVENT, {})).deliveries == (),
    )
    check(
        "a delivery to a disabled endpoint is not redelivered",
        not await redeliver(first.deliveries[0]),
    )
    await set_endpoint_active(ALICE, created.endpoint.id, True)
    check(
        "the owner switches it back on", (await endpoint(created.endpoint.id)).is_active
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def rotation(receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    old = created.secret
    with shifted_wall_clock() as clock:
        new = await rotate_secret(
            ALICE, created.endpoint.id, overlap=timedelta(hours=1)
        )
        check(
            "rotation mints a different secret", new != old and new.startswith("whsec_")
        )
        await emit(ALICE, EVENT, {"n": 5})
        await run_due()
        got = receiver.received[-1]
        header = got.headers[SIGNATURE_HEADER.lower()]
        check("during the overlap both secrets sign", header.count("v1=") == 2)
        for label, s in (("old", old), ("new", new)):
            ok = WebhookVerifier(secrets=(s,)).verify(got.body, header).data == {"n": 5}
            check(f"the {label} secret verifies during the overlap", ok)
        clock.advance(timedelta(hours=1, seconds=1))
        await emit(ALICE, EVENT, {"n": 6})
        await run_due()
        got = receiver.received[-1]
        header = got.headers[SIGNATURE_HEADER.lower()]
        check("after the overlap only the new secret signs", header.count("v1=") == 1)
        try:
            WebhookVerifier(secrets=(old,), tolerance_seconds=10**6).verify(
                got.body, header
            )
            old_ok = True
        except WebhookSignatureError:
            old_ok = False
        check("the old secret no longer verifies", not old_ok)
    try:
        await rotate_secret(BOB, created.endpoint.id)
        crossed = True
    except WebhookEndpointNotFound:
        crossed = False
    check("another owner cannot rotate the endpoint", not crossed)
    try:
        await deliveries_for(BOB, created.endpoint.id)
        read_crossed = True
    except WebhookEndpointNotFound:
        read_crossed = False
    check("another owner cannot read its deliveries", not read_crossed)
    await delete_endpoint(ALICE, created.endpoint.id)


async def rebinding(queue: JobQueue, receiver: Receiver) -> None:
    # A name that answers public at registration and loopback at send.
    install_webhooks(
        queue,
        resolver=fixed_resolver(
            {
                "rebind.example.test": [("93.184.216.34",), ("127.0.0.1",)],
                "pinned.example.test": [("127.0.0.1",)],
            }
        ),
    )
    try:
        with override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", []):
            created = await create_endpoint(
                ALICE, f"http://rebind.example.test:{receiver.port}/hook"
            )
            seen = len(receiver.received)
            emitted = await emit(ALICE, EVENT, {"n": 7})
            await run_due()
        row = await delivery(emitted.deliveries[0])
        check(
            "a name that rebinds to loopback is refused at send",
            row.state is DeliveryState.DEAD_LETTERED,
        )
        tries = await attempts_for(row.id, owner=ALICE)
        check(
            "the attempt is recorded as refused",
            [t.outcome for t in tries] == [AttemptOutcome.REFUSED],
        )
        check("nothing reached the receiver", len(receiver.received) == seen)
        ep = await endpoint(created.endpoint.id)
        check(
            "a target refused at send disables the endpoint (every later event "
            "would be refused the same way)",
            not ep.is_active and ep.disabled_reason == "refused",
            f"{ep.is_active} {ep.disabled_reason!r}",
        )
        await delete_endpoint(ALICE, created.endpoint.id)

        created = await create_endpoint(
            ALICE, f"http://pinned.example.test:{receiver.port}/pinned"
        )
        await emit(ALICE, EVENT, {"n": 8})
        await run_due()
        got = receiver.received[-1]
        check(
            "the send connects to the judged address with the name in Host",
            got.head.startswith("POST /pinned ")
            and got.headers["host"] == f"pinned.example.test:{receiver.port}",
        )
        await delete_endpoint(ALICE, created.endpoint.id)
    finally:
        install_webhooks(queue)


async def hostile_receivers(receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    cases: list[tuple[str, Script, AttemptOutcome]] = [
        ("a receiver that never answers", STALL, AttemptOutcome.TIMEOUT),
        (
            "a 20 KB header line",
            raw(b"HTTP/1.1 200 OK\r\nX-Big: " + b"a" * 20_000 + b"\r\n\r\n"),
            AttemptOutcome.TRANSPORT_ERROR,
        ),
        (
            "200 headers",
            raw(b"HTTP/1.1 200 OK\r\n" + b"X-H: v\r\n" * 200 + b"\r\n"),
            AttemptOutcome.TRANSPORT_ERROR,
        ),
        (
            "a non-HTTP status line",
            raw(b"SSH-2.0-OpenSSH\r\n\r\n"),
            AttemptOutcome.TRANSPORT_ERROR,
        ),
        ("a closed connection", raw(b""), AttemptOutcome.TRANSPORT_ERROR),
        (
            "a 1 MiB body",
            answer(200, b"x" * (1 << 20)),
            AttemptOutcome.SUCCESS,
        ),
    ]
    with override_setting("WEBHOOK_TIMEOUT_SECONDS", 0.5):
        for label, script, expected in cases:
            receiver.scripts[:] = [script]
            emitted = await emit(ALICE, EVENT, {"case": label})
            await attempt_delivery(emitted.deliveries[0], 1, 0)
            tries = await attempts_for(emitted.deliveries[0], owner=ALICE)
            check(
                f"{label}: {expected.value}",
                len(tries) == 1 and tries[0].outcome is expected,
                f"{tries[0].outcome if tries else None}: {tries[0].error if tries else ''}",
            )
            if expected is AttemptOutcome.SUCCESS:
                check(
                    "a huge body is read only to its excerpt",
                    len(tries[0].response_excerpt) <= 512,
                )
    await delete_endpoint(ALICE, created.endpoint.id)


async def hostile_inputs(receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    with override_setting("WEBHOOK_MAX_PAYLOAD_BYTES", 1024):
        try:
            await emit(ALICE, EVENT, {"blob": "x" * 2000})
            big = False
        except WebhookPayloadTooLarge:
            big = True
    check("a body past WEBHOOK_MAX_PAYLOAD_BYTES is refused", big)
    for label, kwargs in (
        ("an over-long event id", {"event_id": "e" * 129}),
        ("an event id with a newline", {"event_id": "a\nb"}),
    ):
        try:
            await emit(ALICE, EVENT, {}, **kwargs)
            ok = False
        except ValueError:
            ok = True
        check(f"{label} is refused", ok)
    try:
        await emit(ALICE, EVENT, {"x": float("nan")})
        nan = False
    except ValueError:
        nan = True
    check("a NaN in the data is refused (no JSON form)", nan)
    try:
        await emit(ALICE, "never.declared", {})
        undeclared = False
    except LookupError:
        undeclared = True
    check("an undeclared event type is refused", undeclared)
    names = [f"test.many{i}" for i in range(65)]
    for name in names:
        register_event_type(WebhookEventType(name, name))
    try:
        await create_endpoint(ALICE, receiver.url(), event_types=names)
        many = False
    except ValueError:
        many = True
    check("an endpoint listing too many event types is refused", many)
    check(
        "nothing was written by a refused emit",
        await WebhookDelivery.objects.filter(endpoint_id=created.endpoint.id).count()
        == 0,
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def leases(db: Database, receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    emitted = await emit(ALICE, EVENT, {"n": 9})
    did = emitted.deliveries[0]
    seen = len(receiver.received)
    results = await asyncio.gather(
        attempt_delivery(did, 1, 0), attempt_delivery(did, 1, 0)
    )
    states = sorted(r["state"] for r in results)
    # The loser either found the attempt held under the winner's live lease
    # (and queued itself for the lease's end) or, when it ran after the
    # winner settled, found it made.
    check(
        "two workers racing for one attempt: one sends",
        states in (["delivered", "skipped"], ["deferred", "delivered"]),
        str(states),
    )
    check("the receiver got it once", len(receiver.received) == seen + 1)

    emitted = await emit(ALICE, EVENT, {"n": 10})
    did = emitted.deliveries[0]
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET state = 'sending', lease_token = 'lost', "
        "lease_until = now() + interval '5 minutes' WHERE id = $1",
        did,
    )
    check("a live lease is not taken", await run_due() == 0)
    # The task for that attempt finds it held: it is not done, it queues itself
    # again for the lease's end on the database clock.
    tasks_before = await task_rows(db)
    deferred = await attempt_delivery(did, 1, 0)
    wait = await db.query_val(
        "SELECT EXTRACT(EPOCH FROM (max(run_at) - now()))::float8 "
        "FROM jorb WHERE job_name = $1",
        TASK_NAME,
    )
    check(
        "a task whose attempt is held under a live lease defers to the lease's "
        "end instead of reporting success",
        deferred["state"] == "deferred"
        and await task_rows(db) == tasks_before + 1
        and 290.0 < float(wait) < 310.0,
        f"{deferred} wait={wait}",
    )
    # Worker clocks do not decide a lease: move this process's clock far
    # ahead and the database still holds it live.
    with shifted_wall_clock() as clock:
        clock.advance(timedelta(minutes=30))
        await run_due()
        check(
            "a lease is judged on the database clock, not this process's",
            (await delivery(did)).lease_token == "lost",
        )
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET lease_until = now() - interval "
        "'1 minute' WHERE id = $1",
        did,
    )
    check("a lapsed lease is taken back", await run_due() == 1)
    check(
        "the lost attempt is made again",
        (await delivery(did)).state is DeliveryState.DELIVERED,
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def failure_after_claim(db: Database, receiver: Receiver) -> None:
    """A failure of this platform's own after the claim — here the
    endpoint's secret no longer decrypts — is a recorded ``error`` attempt,
    retried; the delivery never stays ``sending``."""
    created = await create_endpoint(ALICE, receiver.url())
    emitted = await emit(ALICE, EVENT, {"n": 30})
    did = emitted.deliveries[0]
    await db.execute(
        "UPDATE hyper_webhook_endpoints SET secret = 'not-a-ciphertext' WHERE id = $1",
        created.endpoint.id,
    )
    seen = len(receiver.received)
    outcome = await attempt_delivery(did, 1, 0)
    row = await delivery(did)
    tries = await attempts_for(did, owner=ALICE)
    check(
        "an endpoint that cannot be read is an error attempt, retried — "
        "not a claim left behind",
        outcome["state"] == "retrying"
        and row.state is DeliveryState.RETRYING
        and row.lease_token == ""
        and [t.outcome for t in tries] == [AttemptOutcome.ERROR]
        and len(receiver.received) == seen,
        f"{outcome} {row.state} {[t.outcome for t in tries]}",
    )
    await db.execute(
        "DELETE FROM hyper_webhook_endpoints WHERE id = $1", created.endpoint.id
    )


async def sweep(db: Database, receiver: Receiver) -> None:
    """``sweep_stuck`` recovers what nothing would attempt on its own, and the
    doctor names it until then."""
    created = await create_endpoint(ALICE, receiver.url())
    lapsed = (await emit(ALICE, EVENT, {"n": 31})).deliveries[0]
    lost = (await emit(ALICE, EVENT, {"n": 32})).deliveries[0]
    live = (await emit(ALICE, EVENT, {"n": 33})).deliveries[0]
    # A worker lost an hour ago, a waiting row whose task is gone, and a
    # worker sending now.
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET state = 'sending', lease_token = 'x', "
        "lease_until = now() - interval '1 hour' WHERE id = $1",
        lapsed,
    )
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET next_attempt_at = now() - interval "
        "'1 day' WHERE id = $1",
        lost,
    )
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET state = 'sending', lease_token = 'y', "
        "lease_until = now() + interval '5 minutes' WHERE id = $1",
        live,
    )
    await db.execute("DELETE FROM jorb WHERE job_name = $1", TASK_NAME)
    ctx = DoctorContext(database_url=DB_URL)
    report = {r.name: r for r in await asyncio.to_thread(check_webhook_deliveries, ctx)}
    check(
        "hyper doctor names the two stuck deliveries (not the live one)",
        report["stuck_deliveries"].status is CheckStatus.WARN
        and report["stuck_deliveries"].metric_value == "2",
        report["stuck_deliveries"].message + " " + report["stuck_deliveries"].detail,
    )
    swept = await sweep_stuck()
    rows = {d: await delivery(d) for d in (lapsed, lost, live)}
    check(
        "the sweep puts the lapsed claim back to retrying and requeues the "
        "lost one, each with a task; the live claim is left alone",
        swept == SweepResult(lapsed=1, overdue=1)
        and rows[lapsed].state is DeliveryState.RETRYING
        and rows[lapsed].attempts == 0
        and rows[live].state is DeliveryState.SENDING
        and await task_rows(db) == 2,
        f"{swept} {[r.state for r in rows.values()]} tasks={await task_rows(db)}",
    )
    check("a second sweep finds nothing", await sweep_stuck() == SweepResult(0, 0))
    report = {r.name: r for r in await asyncio.to_thread(check_webhook_deliveries, ctx)}
    check(
        "and the doctor passes once they are recovered",
        report["stuck_deliveries"].status is CheckStatus.PASS,
        report["stuck_deliveries"].message,
    )
    made = [
        await attempt_delivery(lapsed, 1, 0),
        await attempt_delivery(lost, 1, 0),
    ]
    check(
        "their new tasks deliver them",
        [m["state"] for m in made] == ["delivered", "delivered"],
        str(made),
    )
    # An attempt time is judged on the clock it is written on, the platform's
    # (run_due and the sweep compare next_attempt_at with utc_now()); a lease
    # on the database's. A day past a waiting delivery's attempt time on the
    # platform clock, with its task gone, the doctor names it stuck -- though
    # the database's now() has not moved, and the live lease is still live.
    waiting = (await emit(ALICE, EVENT, {"n": 35})).deliveries[0]
    await db.execute("DELETE FROM jorb WHERE job_name = $1", TASK_NAME)
    with shifted_wall_clock() as clock:
        clock.advance(timedelta(days=1))
        moved = {
            r.name: r for r in await asyncio.to_thread(check_webhook_deliveries, ctx)
        }
    check(
        "the doctor judges an attempt time on the platform clock it is written on",
        moved["stuck_deliveries"].metric_value == "1",
        moved["stuck_deliveries"].message + " " + moved["stuck_deliveries"].detail,
    )
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET state = 'cancelled', lease_token = '', "
        "lease_until = NULL WHERE id = ANY($1::bigint[])",
        [live, waiting],
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def generations(receiver: Receiver) -> None:
    """A task queued before a cancel and a redeliver does nothing to the
    redelivered generation: it cannot skip the new generation's backoff."""
    created = await create_endpoint(ALICE, receiver.url())
    receiver.scripts[:] = [answer(500)]
    did = (await emit(ALICE, EVENT, {"n": 34})).deliveries[0]
    await attempt_delivery(did, 1, 0)  # fails: attempt 2 of generation 0 queued
    await set_endpoint_active(ALICE, created.endpoint.id, False)
    await set_endpoint_active(ALICE, created.endpoint.id, True)
    check("it was cancelled", (await delivery(did)).state is DeliveryState.CANCELLED)
    check("the owner redelivers it", await redeliver(did, owner=ALICE))
    receiver.scripts[:] = [answer(500)]
    await attempt_delivery(did, 1, 1)  # generation 1's attempt 1 fails: backoff
    before = await delivery(did)
    early = await attempt_delivery(did, 2, 0)  # the stale generation-0 task
    after = await delivery(did)
    check(
        "the stale task is skipped and the new generation keeps its backoff",
        early["state"] == "skipped"
        and after.state is DeliveryState.RETRYING
        and after.attempts == before.attempts == 1
        and after.next_attempt_at == before.next_attempt_at,
        f"{early} {after.state} {after.attempts}",
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def concurrent_rotation(receiver: Receiver) -> None:
    """Two rotations at once: both secrets they hand out sign — neither is
    lost."""
    created = await create_endpoint(ALICE, receiver.url())
    first, second = await asyncio.gather(
        rotate_secret(ALICE, created.endpoint.id, overlap=timedelta(hours=1)),
        rotate_secret(ALICE, created.endpoint.id, overlap=timedelta(hours=1)),
    )
    ep = await endpoint(created.endpoint.id)
    check(
        "two concurrent rotations: the current and the previous secret are the "
        "two handed out",
        {ep.secret, ep.previous_secret} == {first, second},
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def refused_targets(receiver: Receiver) -> None:
    """Host names no resolver can look up and ports outside the allowlist are
    refusals (the unified 400), never an encoding error out of the resolver."""
    for label, url in (
        ("an empty label", "https://a..example.com/in"),
        ("a 64-character label", f"https://{'a' * 64}.example.com/in"),
        ("a name past 253 characters", "https://" + ".".join(["abcdefghi"] * 26) + "/"),
        ("a label with a stray character", "https://a*b.example.com/in"),
    ):
        try:
            await create_endpoint(ALICE, url)
            outcome = "accepted"
        except WebhookTargetRefused:
            outcome = "refused"
        # blind-except: the defect this proves is a non-refusal exception escaping (UnicodeError); record its type.
        except Exception as exc:
            outcome = type(exc).__name__
        check(f"registration refuses {label}", outcome == "refused", outcome)
    with override_setting("WEBHOOK_ALLOWED_PORTS", [443]):
        try:
            await create_endpoint(ALICE, receiver.url())
            ported = False
        except WebhookTargetRefused as exc:
            ported = "WEBHOOK_ALLOWED_PORTS" in str(exc)
    check("a port outside WEBHOOK_ALLOWED_PORTS is refused", ported)


def _encrypted_report() -> CheckResult:
    ctx = DoctorContext(database_url=DB_URL)
    check_db_connect(ctx)
    return check_encrypted_columns(ctx)[0]


async def secret_key_rotation(db: Database, receiver: Receiver) -> None:
    """Changing SECRET_KEY with the old key in SECRET_KEY_FALLBACKS keeps
    every endpoint readable and delivering; reencrypt_stored moves the stored
    secrets onto the new key; the doctor names what no key decrypts, and what
    only a fallback does."""
    old_key = str(get_setting("SECRET_KEY"))
    new_key = secrets.token_urlsafe(48)
    created = await create_endpoint(ALICE, receiver.url())
    with override_setting("SECRET_KEY", new_key):
        try:
            await endpoints_for(ALICE)
            unreadable = False
        except InvalidToken:
            unreadable = True
        missing = await asyncio.to_thread(_encrypted_report)
    check(
        "without the old key in the fallbacks the endpoint does not read, and "
        "the doctor FAILs naming the column",
        unreadable
        and missing.status is CheckStatus.FAIL
        and "WebhookEndpoint.secret" in missing.detail,
        f"{unreadable} {missing.status} {missing.detail}",
    )
    with (
        override_setting("SECRET_KEY", new_key),
        override_setting("SECRET_KEY_FALLBACKS", [old_key]),
    ):
        listed = await endpoints_for(ALICE)
        stale = await asyncio.to_thread(_encrypted_report)
        did = (await emit(ALICE, EVENT, {"n": 40})).deliveries[0]
        delivered = await attempt_delivery(did, 1, 0)
        header = receiver.received[-1].headers[SIGNATURE_HEADER.lower()]
        verified = WebhookVerifier(secrets=(created.secret,)).verify(
            receiver.received[-1].body, header
        )
        check(
            "with the old key a fallback the endpoint reads, signs with its "
            "secret and delivers; the doctor WARNs",
            [e.id for e in listed] == [created.endpoint.id]
            and delivered["state"] == "delivered"
            and verified.data == {"n": 40}
            and stale.status is CheckStatus.WARN,
            f"{delivered} {stale.status} {stale.message}",
        )
        moved = await reencrypt_stored(WebhookEndpoint, db=db)
        again = await reencrypt_stored(WebhookEndpoint, db=db)
        current = await asyncio.to_thread(_encrypted_report)
    check(
        "reencrypt_stored moves the stored secret onto the new key once; the "
        "doctor passes",
        moved == 1 and again == 0 and current.status is CheckStatus.PASS,
        f"moved={moved} again={again} {current.status} {current.message}",
    )
    with override_setting("SECRET_KEY", new_key):
        ep = (await endpoints_for(ALICE))[0]
    check(
        "and it reads under the new key alone, unchanged",
        ep.secret == created.secret,
    )
    await db.execute(
        "DELETE FROM hyper_webhook_endpoints WHERE id = $1", created.endpoint.id
    )


async def owner_scoped_attempts(receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    did = (await emit(ALICE, EVENT, {"n": 35})).deliveries[0]
    await attempt_delivery(did, 1, 0)
    check(
        "attempts_for is owner-scoped: another owner reads none",
        len(await attempts_for(did, owner=ALICE)) == 1
        and await attempts_for(did, owner=BOB) == []
        and len(await attempts_for(did, owner=None)) == 1,
    )
    await delete_endpoint(ALICE, created.endpoint.id)


async def workers(db: Database, queue: JobQueue, receiver: Receiver) -> None:
    created = await create_endpoint(ALICE, receiver.url())
    # A claim whose worker was lost, with no task left: only the idle
    # workers' sweep (install_webhooks registered it) can bring it back.
    stuck = (await emit(ALICE, EVENT, {"n": 12}, event_id="swept-by-idle")).deliveries[
        0
    ]
    await db.execute(
        "UPDATE hyper_webhook_deliveries SET state = 'sending', lease_token = 'x', "
        "lease_until = now() - interval '1 minute' WHERE id = $1",
        stuck,
    )
    await db.execute("DELETE FROM jorb WHERE job_name = $1", TASK_NAME)
    queue.start()
    try:
        emitted = await emit(ALICE, EVENT, {"n": 11}, event_id="by-the-queue")
        did = emitted.deliveries[0]

        async def arrived() -> bool:
            return (await delivery(did)).state is DeliveryState.DELIVERED

        async def recovered() -> bool:
            return (await delivery(stuck)).state is DeliveryState.DELIVERED

        await await_until(arrived, timeout_s=30.0, desc="the queue delivers")
        check("the queue's workers deliver an emitted event", await arrived())
        check(
            "the receiver got it",
            any(
                r.headers.get(EVENT_ID_HEADER.lower()) == "by-the-queue"
                for r in receiver.received
            ),
        )
        await await_until(recovered, timeout_s=30.0, desc="the idle sweep recovers")
        check(
            "an idle worker's sweep recovers a lost claim with no task, and it "
            "is delivered",
            await recovered(),
        )
    finally:
        queue.stop()
    await delete_endpoint(ALICE, created.endpoint.id)


async def emit_on_another_handle(db: Database, receiver: Receiver) -> None:
    """``emit(db=)``: a service verb that writes through its own handle — not
    the process default — joins ITS transaction with the event, so the event
    goes out exactly when that handle's change commits. Without ``db=`` the
    emit opens its own block on the process default, a handle that does not
    know the other one's transaction is open."""
    created = await create_endpoint(ALICE, receiver.url(), event_types=[EVENT])
    other = Database(DB_URL)
    await other.connect()
    try:
        before = await task_rows(db)
        try:
            async with other.transaction():
                await emit(ALICE, EVENT, {"n": 21}, event_id="other-rolled", db=other)
                raise RuntimeError("roll it back")
        except RuntimeError:
            pass
        check(
            "an emit on another handle's rolled-back transaction leaves no "
            "delivery and no task",
            await WebhookDelivery.objects.filter(event_id="other-rolled").count() == 0
            and await task_rows(db) == before,
        )
        async with other.transaction():
            emitted = await emit(
                ALICE, EVENT, {"n": 22}, event_id="other-committed", db=other
            )
        seen = await WebhookDelivery.objects.filter(event_id="other-committed").count()
        check(
            "committed on that handle, the emit is one delivery and its task",
            len(emitted.deliveries) == 1
            and seen == 1
            and await task_rows(db) == before + 1,
            f"seen={seen}",
        )
        check("and it is delivered", await run_due() == 1)

        # The flow's innermost transaction is the process default's, opened
        # inside other's: the attempt job rides the EMIT's handle (enqueued
        # with using=other), so it commits and rolls back with other's
        # deliveries, not with the block around the emit.
        before = await task_rows(db)
        try:
            async with other.transaction():
                try:
                    async with db.transaction():
                        await emit(
                            ALICE, EVENT, {"n": 23}, event_id="kept-by-other", db=other
                        )
                        raise RuntimeError("roll back the inner block on db")
                except RuntimeError:
                    pass
        except RuntimeError:
            pass
        kept = await WebhookDelivery.objects.filter(event_id="kept-by-other").count()
        check(
            "the emit's attempt rides the emit's handle: rolling back the "
            "innermost block on another handle keeps the delivery and its task",
            kept == 1 and await task_rows(db) == before + 1,
            f"kept={kept} tasks={await task_rows(db)} before={before}",
        )
        before = await task_rows(db)
        try:
            async with other.transaction():
                async with db.transaction():
                    await emit(
                        ALICE, EVENT, {"n": 24}, event_id="gone-with-other", db=other
                    )
                raise RuntimeError("roll back other, the emit's handle")
        except RuntimeError:
            pass
        gone_rows = await WebhookDelivery.objects.filter(
            event_id="gone-with-other"
        ).count()
        check(
            "and is gone with the emit's handle's ROLLBACK though the innermost "
            "block on another handle committed",
            gone_rows == 0 and await task_rows(db) == before,
            f"deliveries={gone_rows} tasks={await task_rows(db)} before={before}",
        )
        await run_due()
    finally:
        await other.disconnect()
    await delete_endpoint(ALICE, created.endpoint.id)


def policy_check() -> None:
    ctx = DoctorContext()
    with override_setting("DEBUG", False), override_setting("WEBHOOK_ALLOW_HTTP", True):
        loose = check_webhook_target_policy(ctx)[0]
    check(
        "doctor fails loosened target checks with DEBUG off",
        loose.status is CheckStatus.FAIL,
    )
    with (
        override_setting("WEBHOOK_ALLOW_HTTP", False),
        override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", []),
    ):
        strict = check_webhook_target_policy(ctx)[0]
    check("doctor passes the production policy", strict.status is CheckStatus.PASS)


async def filtered_endpoints(db: Database, receiver: Receiver) -> None:
    """An endpoint's filters: an event reaches it only when its data holds,
    for every filtered field, one of the accepted values."""
    owner = EntityRef("org", 777)
    narrow = await create_endpoint(
        owner,
        receiver.url(),
        event_types=[EVENT],
        filters={"service_id": [3], "urgency": ["high"]},
    )
    wide = await create_endpoint(owner, receiver.url(), event_types=[EVENT])

    async def reached(data: dict[str, JSONValue], event_id: str) -> set[int]:
        async with db.transaction():
            done = await emit(owner, EVENT, data, event_id=event_id)
        rows = await WebhookDelivery.objects.filter(id__in=list(done.deliveries)).all()
        return {r.endpoint_id for r in rows}

    n, w = narrow.endpoint.id, wide.endpoint.id
    check(
        "every filtered field matches: both endpoints",
        await reached({"service_id": 3, "urgency": "high"}, "f-1") == {n, w},
    )
    check(
        "one field does not: only the unfiltered endpoint",
        await reached({"service_id": 3, "urgency": "low"}, "f-2") == {w},
    )
    check(
        "a filtered field the event lacks matches nothing",
        await reached({"urgency": "high"}, "f-3") == {w},
    )
    check(
        "true is not 1",
        await reached({"service_id": True, "urgency": "high"}, "f-4") == {w},
    )
    async with db.transaction():
        batch = await emit_many(
            [
                WebhookEvent(owner, EVENT, {"service_id": 3, "urgency": "high"}, "f-5"),
                WebhookEvent(owner, EVENT, {"service_id": 4, "urgency": "high"}, "f-6"),
            ]
        )
    check(
        "emit_many filters the same way",
        len(batch[0].deliveries) == 2 and len(batch[1].deliveries) == 1,
        repr(batch),
    )
    await set_endpoint_filters(owner, n, {})
    check(
        "filters cleared: everything of its types",
        await reached({"service_id": 9}, "f-7") == {n, w},
    )
    refused = []
    for bad in (
        {"Bad-Key": [1]},
        {"k": []},
        {"k": [1.5]},
        {"k": [None]},
        {"k": "abc"},
        {"k": ["x" * 300]},
        {f"k{i}": [1] for i in range(9)},
    ):
        try:
            await create_endpoint(
                owner, receiver.url(), event_types=[EVENT], filters=bad
            )
        except TypeError, ValueError:
            refused.append(True)
        else:
            refused.append(False)
    check("a malformed filter is refused at registration", all(refused), str(refused))
    # Leave the table as found: later cases count every endpoint's secret.
    for endpoint_id in (n, w):
        await delete_endpoint(owner, endpoint_id)


async def subscription_rows(db: Database, receiver: Receiver) -> None:
    """What an endpoint subscribes to is rows of their own tables, typed —
    never a document inside the endpoint row — and reads back as given."""
    owner = EntityRef("org", 778)
    created = await create_endpoint(
        owner,
        receiver.url(),
        event_types=[EVENT, OTHER_EVENT],
        filters={"service_id": [3, 4], "urgent": [True], "region": ["eu", "us"]},
    )
    eid = created.endpoint.id
    types = await db.query(
        "SELECT event_type FROM hyper_webhook_endpoint_event_types "
        "WHERE endpoint_id = $1 ORDER BY id",
        eid,
    )
    check(
        "each listed event type is a row",
        [r["event_type"] for r in types] == [EVENT, OTHER_EVENT],
        repr(types),
    )
    rows = await db.query(
        "SELECT field_name, kind, text_value, int_value, bool_value "
        "FROM hyper_webhook_endpoint_filters WHERE endpoint_id = $1 ORDER BY id",
        eid,
    )
    check(
        "each accepted value is a row, in the column its kind names",
        [
            (
                r["field_name"],
                r["kind"],
                r["text_value"],
                r["int_value"],
                r["bool_value"],
            )
            for r in rows
        ]
        == [
            ("service_id", "integer", None, 3, None),
            ("service_id", "integer", None, 4, None),
            ("urgent", "boolean", None, None, True),
            ("region", "text", "eu", None, None),
            ("region", "text", "us", None, None),
        ],
        repr(rows),
    )
    columns = await db.query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() "
        "AND table_name = 'hyper_webhook_endpoints'"
    )
    names = {c["column_name"] for c in columns}
    check(
        "the endpoint row holds no subscription document",
        "event_types" not in names and "filters" not in names,
        sorted(names),
    )
    read = (await endpoint_subscriptions([created.endpoint]))[eid]
    check(
        "the subscription reads back as registered, and as create answered it",
        read == created.subscription
        and read.event_types == (EVENT, OTHER_EVENT)
        and dict(read.filters)
        == {"service_id": (3, 4), "urgent": (True,), "region": ("eu", "us")},
        repr(read),
    )
    bare = await create_endpoint(owner, receiver.url())
    check(
        "an endpoint listing nothing subscribes to everything, unnarrowed",
        (await endpoint_subscriptions([bare.endpoint]))[bare.endpoint.id]
        == EndpointSubscription((), frozendict()),
    )

    async def reached(
        event_type: str, data: dict[str, JSONValue], event_id: str
    ) -> set[int]:
        async with db.transaction():
            done = await emit(owner, event_type, data, event_id=event_id)
        found = await WebhookDelivery.objects.filter(id__in=list(done.deliveries)).all()
        return {r.endpoint_id for r in found}

    b = bare.endpoint.id
    match = {"service_id": 4, "urgent": True, "region": "us"}
    check(
        "every field holds an accepted value: delivered",
        await reached(EVENT, match, "s-1") == {eid, b},
    )
    check(
        "an integral float is the integer it equals",
        await reached(EVENT, {**match, "service_id": 4.0}, "s-2") == {eid, b},
    )
    check(
        "a nested document or a value past 64 bits matches no filter",
        await reached(EVENT, {**match, "region": ["us"]}, "s-3") == {b}
        and await reached(EVENT, {**match, "service_id": 2**70}, "s-4") == {b},
    )
    await set_endpoint_filters(owner, eid, {"region": ["eu"]})
    check(
        "set_endpoint_filters replaces the rows",
        dict((await endpoint_subscriptions([created.endpoint]))[eid].filters)
        == {"region": ("eu",)}
        and await reached(EVENT, {"region": "eu"}, "s-5") == {eid, b}
        and await reached(EVENT, {"region": "us"}, "s-6") == {b},
    )
    try:
        await create_endpoint(owner, receiver.url(), filters={"k": [2**63]})
    except ValueError:
        past_bigint = True
    else:
        past_bigint = False
    check("an accepted integer past 64 bits is refused", past_bigint)
    await delete_endpoint(owner, eid)
    left = await db.query_val(
        "SELECT (SELECT count(*) FROM hyper_webhook_endpoint_event_types "
        "        WHERE endpoint_id = $1) "
        "     + (SELECT count(*) FROM hyper_webhook_endpoint_filters "
        "        WHERE endpoint_id = $1)",
        eid,
    )
    check("a deleted endpoint takes its subscription rows", left == 0, repr(left))
    await delete_endpoint(owner, b)


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    receiver = Receiver()
    await receiver.start()
    register_event_type(WebhookEventType(EVENT, "Something happened"))
    register_event_type(WebhookEventType(OTHER_EVENT, "Something else"))
    try:
        # the job engine's tables, functions and triggers, as hyper setup makes them
        await jobs_schema.install(db)
        await fresh_tables(db)
        queue = JobQueue(db, name=QUEUE, workers=1, poll_interval_seconds=0.05)
        # A one-second sweep, so the workers case sees the idle workers
        # recover a lost claim within the test.
        with override_setting("WEBHOOK_SWEEP_INTERVAL_SECONDS", 1.0):
            attempt_job = install_webhooks(queue)
        check(
            "install_webhooks returns its delivery job class, the class every "
            "attempt row names",
            attempt_job is AttemptDelivery and job_name_of(attempt_job) == TASK_NAME,
            repr(attempt_job),
        )
        with (
            override_setting("SECRET_KEY", secrets.token_urlsafe(48)),
            override_setting("WEBHOOK_ALLOW_HTTP", True),
            override_setting("WEBHOOK_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]),
        ):
            await registration(db, receiver)
            await transactions_and_idempotency(db, receiver)
            await batch_emit(db, receiver)
            await filtered_endpoints(db, receiver)
            await subscription_rows(db, receiver)
            await emit_on_another_handle(db, receiver)
            await retries_dead_letter_redeliver(db, receiver)
            await gone(receiver)
            await rotation(receiver)
            await rebinding(queue, receiver)
            await hostile_receivers(receiver)
            await hostile_inputs(receiver)
            await leases(db, receiver)
            await failure_after_claim(db, receiver)
            await sweep(db, receiver)
            await generations(receiver)
            await concurrent_rotation(receiver)
            await owner_scoped_attempts(receiver)
            await secret_key_rotation(db, receiver)
            await refused_targets(receiver)
            await workers(db, queue, receiver)
        policy_check()
    finally:
        await receiver.stop()
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
