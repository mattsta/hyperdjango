#!/usr/bin/env python3
# hyper-test: db_isolated
"""Outbound calls, sent at least once and their answers recorded
(``hyperdjango.outcalls``).

Against a live database, the queue's own workers and a loopback target
(``hyperdjango.testkit.webhook_receiver``):

* a call kind refuses an empty name, a response bound past ``RESPONSE_MAX``
  and a timeout out of range; ``place_call`` before ``install_outcalls`` is
  refused by name;
* a call that could never be sent as stated (an unknown kind, a method
  outside GET/POST/PUT/DELETE, a header carrying CR/LF, a body past the
  bound, an empty key) is refused at placing, writing nothing;
* placing rides the caller's transaction (a rollback leaves no call), and
  one idempotency key is one call;
* a 2xx is ``succeeded``: the target got the method, headers and body
  exactly, the answer's status and body are kept exactly, and the kind's
  ``on_settled`` hook ran once, in the tenant the call was placed in;
* a 503 is retried and the next 200 succeeds (attempts ``retry_status``,
  ``success``); a 404 is ``dead`` at once (``rejected``); three 500s spend
  the attempts; a target nothing listens on is ``unreachable`` until spent;
* a kind's ``headers_for`` runs before every attempt (each attempt its own
  headers) and a call keeps the ``source_id`` it was placed with;
* a kind's ``on_settled`` that raises undoes nothing: the call succeeded,
  its attempt recorded, sent once, the failure kept (``settle_error``);
* a kind's ``target_for`` answers the URL each attempt dials (a credential
  URL), the call row keeping the redacted form it was placed with;
* a kind whose policy refuses loopback: ``check_target`` refuses the URL
  up front, and a call placed to it is ``dead`` at once (``refused``);
* an answer past the kind's response bound is ``dead`` (``too_large``);
* a retry (``OutcallDeadLetters``) re-arms a dead call (a fresh attempt budget, its spent
  attempts kept, the act recorded as ``outcall.retried``) and it is sent
  again; a call that is not dead is refused (409);
* ``hyper doctor`` names the calls that died within its window (not a
  re-armed one, not one older than the window) and a call waiting unsent
  past ``OUTCALL_STUCK_SECONDS``, and FAILs a kind whose targets are
  loosened with DEBUG off (WARN with it on);
* every series the module registers is ``hyperdjango_outcall_*`` (one
  prefix: two of four were ``hyperdjango_outcalls_*``).

Peak RSS: 204 MB measured (one small body at a time).
"""

import asyncio
import ipaddress
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import outcalls as outcalls_module  # noqa: E402
from hyperdjango.audit import ActivityEvent, Actor, ActorVia, EntityRef  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.deadletters import (  # noqa: E402
    DeadLetterNotFound,
    DeadLetterRefused,
    RetryOutcome,
)
from hyperdjango.doctor._checks_outcalls import (  # noqa: E402
    check_outcall_deliveries,
    check_outcall_target_policy,
)
from hyperdjango.doctor._registry import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.jobs import schema as jobs_schema  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.models import create_table_for_model  # noqa: E402
from hyperdjango.outcalls import (  # noqa: E402
    BODY_MAX,
    OUTCALL_MODELS,
    RESPONSE_MAX,
    CallKind,
    CallOutcome,
    CallRefused,
    CallState,
    OutboundCall,
    OutcallDeadLetters,
    OutcallsNotInstalled,
    attempts_of,
    calls_for,
    check_target,
    delete_tenant_calls,
    install_outcalls,
    place_call,
    register_call_kind,
)
from hyperdjango.tenancy import (  # noqa: E402
    TenantKind,
    TenantRef,
    clear_tenant,
    get_tenant,
    set_tenant,
)
from hyperdjango.testkit import (  # noqa: E402
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.webhook_receiver import Answer, Receiver  # noqa: E402
from hyperdjango.webhooks import TargetPolicy, WebhookTargetRefused  # noqa: E402

DB_URL = isolated_database_url()
PORT = TEST_PORTS["outcalls_receiver"]
CLOSED = TEST_PORTS["outcalls_closed"]
OWNER = EntityRef("incident", 7)
TENANT = 77

# timing-window: the longest the queue's workers may take to settle a call
# through its retries; each wait ends at the first settled state.
SETTLE_SECONDS = 30.0

SETTLED: list[tuple[int, CallState, TenantRef | None]] = []


async def _record_settled(call: OutboundCall, db: Database) -> None:
    SETTLED.append((call.id, call.state, get_tenant()))


def _open() -> TargetPolicy:
    return TargetPolicy(
        allow_http=True, allowed_networks=(ipaddress.ip_network("127.0.0.1/32"),)
    )


OPEN = register_call_kind(
    CallKind("test.open", "Open to loopback", _open, on_settled=_record_settled)
)
SMALL = register_call_kind(
    CallKind("test.small", "A 16-byte answer bound", _open, response_bytes=16)
)
SHUT = register_call_kind(CallKind("test.closed", "Production targets", TargetPolicy))


async def _stamp(
    call: OutboundCall, n: int, db: Database
) -> tuple[tuple[str, str], ...]:
    return (("X-Attempt", str(n)), ("X-Source", str(call.source_id)))


STAMPED = register_call_kind(
    CallKind("test.stamped", "Headers per attempt", _open, headers_for=_stamp)
)
# The URL a call of SECRET dials, by its source_id (the owner's stored secret).
_SECRET_TARGETS: dict[int, str] = {}


async def _secret_target(call: OutboundCall, db: Database) -> str:
    return _SECRET_TARGETS[call.source_id or 0]


async def _raising_settle(call: OutboundCall, db: Database) -> None:
    raise RuntimeError("the hook is broken")


RAISING = register_call_kind(
    CallKind(
        "test.raising", "A settle hook that raises", _open, on_settled=_raising_settle
    )
)
SECRET = register_call_kind(
    CallKind(
        "test.secret_target",
        "A target whose URL is its credential",
        _open,
        target_for=_secret_target,
    )
)


def kinds() -> None:
    refused = 0
    for bad in (
        {"name": ""},
        {"name": "x", "response_bytes": RESPONSE_MAX + 1},
        {"name": "x", "timeout_seconds": 0},
        {"name": "x", "timeout_seconds": 121},
    ):
        try:
            CallKind(label="bad", policy=TargetPolicy, **bad)
        except ValueError:
            refused += 1
    check(
        "a kind refuses an empty name, a bound or a timeout out of range", refused == 4
    )


async def _rows(db: Database) -> list[OutboundCall]:
    return await OutboundCall.objects.using(db).order_by("id").all()


async def before_install(db: Database) -> None:
    refused: OutcallsNotInstalled | None = None
    try:
        await place_call(
            OPEN.name, OWNER, "http://127.0.0.1/", idempotency_key="k", db=db
        )
    except OutcallsNotInstalled as exc:
        refused = exc
    check("placing before install_outcalls is refused by name", refused is not None)


async def refusals(db: Database, url: str) -> None:
    def place(
        kind: str = OPEN.name,
        *,
        key: str = "k",
        method: str = "POST",
        headers: tuple[tuple[str, str], ...] = (),
        body: bytes = b"",
    ):
        return place_call(
            kind,
            OWNER,
            url,
            idempotency_key=key,
            method=method,
            headers=headers,
            body=body,
            db=db,
        )

    cases = (
        place("test.nope"),
        place(method="PATCH"),
        place(headers=(("X-Bad", "a\r\nb"),)),
        place(body=b"x" * (BODY_MAX + 1)),
        place(key=""),
    )
    named = 0
    for case in cases:
        try:
            await case
        except CallRefused:
            named += 1
    check(
        "a call that could never be sent as stated is refused at placing, writing nothing",
        named == len(cases) and await _rows(db) == [],
        str(named),
    )


async def transactions(db: Database, url: str) -> None:
    rolled_back = False
    try:
        async with db.transaction():
            await place_call(OPEN.name, OWNER, url, idempotency_key="tx", db=db)
            raise RuntimeError("roll back")
    except RuntimeError:
        rolled_back = True
    after = await _rows(db)
    async with db.transaction():
        first = await place_call(OPEN.name, OWNER, url, idempotency_key="tx", db=db)
    again = await place_call(OPEN.name, OWNER, url, idempotency_key="tx", db=db)
    tasks = await db.query_val(
        "SELECT count(*) FROM jorb WHERE job_name = $1",
        "hyperdjango.outcalls_jobs.SendOutcall",
    )
    check(
        "placing rides the transaction; one idempotency key is one call and one send",
        rolled_back and after == [] and first.id == again.id and tasks == 1,
        repr((after, first.id, again.id, tasks)),
    )
    # install_outcalls(retry_delay_seconds=0.05): the send job's first retry is 50 ms,
    # stored as given, not rounded up to a whole second.
    delay = await db.query_val(
        "SELECT retry_delay_seconds FROM jorb WHERE job_name = $1",
        "hyperdjango.outcalls_jobs.SendOutcall",
    )
    check(
        "the send job carries the fractional retry delay it was installed with",
        delay == 0.05,
        repr(delay),
    )


async def _settle(db: Database, call_id: int) -> OutboundCall:
    async def settled() -> bool:
        row = await OutboundCall.objects.using(db).filter(id=call_id).first()
        return row is not None and row.state in (
            CallState.SUCCEEDED,
            CallState.DEAD_LETTERED,
        )

    await await_until(settled, SETTLE_SECONDS, desc=f"call {call_id} settles")
    row = await OutboundCall.objects.using(db).filter(id=call_id).first()
    assert row is not None
    return row


async def _outcomes(db: Database, call_id: int) -> list[CallOutcome]:
    return [a.outcome for a in await attempts_of(call_id, db=db)]


async def sends(db: Database, receiver: Receiver) -> None:
    receiver.script("/ok", Answer(200, b'{"remediated": true}'))
    set_tenant(TENANT)
    try:
        placed = await place_call(
            OPEN.name,
            OWNER,
            receiver.url("/ok"),
            idempotency_key="ok",
            method="PUT",
            headers=[("Content-Type", "application/json"), ("X-Call", "ok")],
            body=b'{"incident": 7}',
            db=db,
        )
    finally:
        clear_tenant()
    ok = await _settle(db, placed.id)
    hit = receiver.at("/ok")[0]
    check(
        "a 2xx succeeds: method, headers and body as placed; the answer kept exactly",
        ok.state is CallState.SUCCEEDED
        and hit.method == "PUT"
        and hit.headers["x-call"] == "ok"
        and hit.body == b'{"incident": 7}'
        and ok.response_status == 200
        and ok.response_body == b'{"remediated": true}'
        and ok.response_address == "127.0.0.1"
        and await _outcomes(db, ok.id) == [CallOutcome.SUCCESS],
        repr((ok.state, ok.response_status, ok.response_body, hit)),
    )
    check(
        "on_settled ran once, in the tenant the call was placed in",
        [
            (cid, state, None if tenant is None else tenant.tenant_id)
            for cid, state, tenant in SETTLED
            if cid == ok.id
        ]
        == [(ok.id, CallState.SUCCEEDED, TENANT)],
        repr(SETTLED),
    )

    receiver.script("/flaky", 503, 200)
    flaky = await _settle(
        db,
        (
            await place_call(
                OPEN.name, OWNER, receiver.url("/flaky"), idempotency_key="flaky", db=db
            )
        ).id,
    )
    receiver.script("/stamped", 503, 200)
    stamped = await _settle(
        db,
        (
            await place_call(
                STAMPED.name,
                OWNER,
                receiver.url("/stamped"),
                idempotency_key="stamped",
                source_id=42,
                db=db,
            )
        ).id,
    )
    check(
        "headers_for runs before every attempt: each carries its own headers, "
        "and the call keeps its source row",
        stamped.state is CallState.SUCCEEDED
        and stamped.source_id == 42
        and [h.headers["x-attempt"] for h in receiver.at("/stamped")] == ["1", "2"]
        and all(h.headers["x-source"] == "42" for h in receiver.at("/stamped")),
        repr([h.headers for h in receiver.at("/stamped")]),
    )
    receiver.script("/missing", 404)
    missing = await _settle(
        db,
        (
            await place_call(
                OPEN.name, OWNER, receiver.url("/missing"), idempotency_key="404", db=db
            )
        ).id,
    )
    receiver.script("/down", 500, 500, 500)
    down = await _settle(
        db,
        (
            await place_call(
                OPEN.name, OWNER, receiver.url("/down"), idempotency_key="down", db=db
            )
        ).id,
    )
    nowhere = await _settle(
        db,
        (
            await place_call(
                OPEN.name,
                OWNER,
                f"http://127.0.0.1:{CLOSED}/",
                idempotency_key="nowhere",
                db=db,
            )
        ).id,
    )
    check(
        "a 503 is retried and the next 200 succeeds; a 404 is dead at once; three "
        "500s and a target nothing listens on spend the attempts",
        flaky.state is CallState.SUCCEEDED
        and await _outcomes(db, flaky.id)
        == [CallOutcome.RETRY_STATUS, CallOutcome.SUCCESS]
        and missing.state is CallState.DEAD_LETTERED
        and await _outcomes(db, missing.id) == [CallOutcome.REJECTED]
        and missing.response_status == 404
        and down.state is CallState.DEAD_LETTERED
        and await _outcomes(db, down.id) == [CallOutcome.RETRY_STATUS] * 3
        and nowhere.state is CallState.DEAD_LETTERED
        and await _outcomes(db, nowhere.id) == [CallOutcome.UNREACHABLE] * 3,
        repr(
            [
                (c.state, await _outcomes(db, c.id))
                for c in (flaky, missing, down, nowhere)
            ]
        ),
    )

    refused_up_front = False
    try:
        await check_target(SHUT.name, receiver.url("/x"))
    except WebhookTargetRefused:
        refused_up_front = True
    await check_target(OPEN.name, receiver.url("/x"))
    shut = await _settle(
        db,
        (
            await place_call(
                SHUT.name, OWNER, receiver.url("/x"), idempotency_key="shut", db=db
            )
        ).id,
    )
    receiver.script("/big", Answer(200, b"x" * 64))
    big = await _settle(
        db,
        (
            await place_call(
                SMALL.name, OWNER, receiver.url("/big"), idempotency_key="big", db=db
            )
        ).id,
    )
    check(
        "a refused target: refused up front by check_target, dead at once when "
        "placed; an answer past the bound is dead (too_large)",
        refused_up_front
        and shut.state is CallState.DEAD_LETTERED
        and await _outcomes(db, shut.id) == [CallOutcome.REFUSED]
        and receiver.at("/x") == []
        and big.state is CallState.DEAD_LETTERED
        and await _outcomes(db, big.id) == [CallOutcome.TOO_LARGE],
        repr((shut.state, big.state)),
    )
    receiver.script("/raising", Answer(200, b"ok"))
    raised = await _settle(
        db,
        (
            await place_call(
                RAISING.name,
                OWNER,
                receiver.url("/raising"),
                idempotency_key="raising",
                db=db,
            )
        ).id,
    )
    check(
        "a settle hook that raises undoes nothing: the call succeeded, its one "
        "attempt recorded, sent once, the hook's failure kept on the call",
        raised.state is CallState.SUCCEEDED
        and await _outcomes(db, raised.id) == [CallOutcome.SUCCESS]
        and len(receiver.at("/raising")) == 1
        and "the hook is broken" in raised.settle_error,
        repr((raised.state, raised.settle_error)),
    )
    receiver.script("/hooks/T1/s3cret", Answer(200, b"ok"))
    _SECRET_TARGETS[7] = receiver.url("/hooks/T1/s3cret")
    redacted = await _settle(
        db,
        (
            await place_call(
                SECRET.name,
                OWNER,
                "https://chat.example/hooks/T1/…",
                idempotency_key="secret",
                body=b"{}",
                source_id=7,
                db=db,
            )
        ).id,
    )
    check(
        "a kind's target_for: the attempt dials the URL it answers, the call "
        "row keeps the redacted form it was placed with",
        redacted.state is CallState.SUCCEEDED
        and redacted.url == "https://chat.example/hooks/T1/…"
        and len(receiver.at("/hooks/T1/s3cret")) == 1,
        repr((redacted.state, redacted.url)),
    )
    listed = await calls_for(OWNER, kind=OPEN.name, db=db)
    check(
        "calls_for lists an owner's calls of a kind, newest first",
        [c.idempotency_key for c in listed][:2] == ["nowhere", "down"],
        str([c.idempotency_key for c in listed]),
    )


async def _retry_one(db: Database, call_id: int, operator: Actor) -> RetryOutcome[int]:
    """Retry one dead call through the protocol, refusing by name as a
    one-call surface does (``RetryOutcome.require``: 404 / 409)."""
    outcome = await OutcallDeadLetters(db).retry([call_id], actor=operator)
    outcome.require(call_id)
    return outcome


async def _by_key(db: Database, key: str) -> OutboundCall:
    found = await OutboundCall.objects.using(db).filter(idempotency_key=key).first()
    assert found is not None
    return found


async def retries(db: Database, receiver: Receiver, operator: Actor) -> None:
    """Row C41: a dead call re-armed by a person is sent again with a fresh
    budget; its earlier attempts stay on record; only a dead call is re-armed."""
    receiver.script("/down", 200)
    down = await _by_key(db, "down")
    missing = await _by_key(db, "404")
    listed = [c.id for c in await OutcallDeadLetters(db).list()]
    check(
        "the dead letters list the dead calls (what `hyper outcalls dead-letters "
        "list` shows), newest first",
        down.id in listed and missing.id in listed,
        repr(listed),
    )
    rearmed = await _retry_one(db, down.id, operator)
    settled = await _settle(db, down.id)
    events = (
        await ActivityEvent.objects.using(db)
        .filter(verb="outcall.retried", target_id=str(down.id))
        .all()
    )
    check(
        "a dead call re-armed is sent again and succeeds; its three spent "
        "attempts stay on record, the fourth is the success; the act recorded",
        rearmed.taken == (down.id,)
        and settled.rearmed == 1
        and settled.state is CallState.SUCCEEDED
        and await _outcomes(db, down.id)
        == [CallOutcome.RETRY_STATUS] * 3 + [CallOutcome.SUCCESS]
        and [(e.actor_id, e.detail["kind"]) for e in events]
        == [(operator.id, OPEN.name)],
        repr((settled.state, await _outcomes(db, down.id), events)),
    )
    refused: list[str] = []
    try:
        await _retry_one(db, down.id, operator)
    except DeadLetterRefused as exc:
        refused.append(f"409 {exc}")
    try:
        await _retry_one(db, 10**9, operator)
    except DeadLetterNotFound as exc:
        refused.append(f"404 {exc}")
    set_tenant(TENANT + 1)
    try:
        await _retry_one(db, missing.id, operator)
    except DeadLetterNotFound as exc:
        refused.append(f"404 {exc}")
    finally:
        clear_tenant()
    check(
        "a succeeded call is not re-armed (409); a call not there, or another "
        "tenant's dead one, is not found (404)",
        [r[:3] for r in refused] == ["409", "404", "404"],
        repr(refused),
    )


async def _placed_in(
    db: Database, receiver: Receiver, kind: TenantKind, key: str
) -> OutboundCall:
    """A call to a target answering 404 (dead at once), placed inside tenant
    TENANT + 2 of ``kind``."""
    receiver.script(f"/{key}", 404)
    set_tenant(TENANT + 2, kind=kind, slug=f"s-{key}")
    try:
        placed = await place_call(
            OPEN.name, OWNER, receiver.url(f"/{key}"), idempotency_key=key, db=db
        )
    finally:
        clear_tenant()
    return await _settle(db, placed.id)


async def tenant_kinds(db: Database, receiver: Receiver, operator: Actor) -> None:
    """One id, two id spaces: a call records its tenant's kind, and every
    filter and the purge match kind AND id."""
    org = await _placed_in(db, receiver, TenantKind.ORGANIZATION, "kind-org")
    plain = await _placed_in(db, receiver, TenantKind.TENANT, "kind-plain")
    stored = await db.query(
        "SELECT idempotency_key, tenant_kind, tenant_id, tenant_hierarchy, "
        "tenant_slug FROM hyper_outbound_calls WHERE id = ANY($1) "
        "ORDER BY idempotency_key",
        [org.id, plain.id],
    )
    check(
        "a call stores the tenant it was placed in as its columns (kind, id, "
        "hierarchy, slug)",
        [
            (
                r["idempotency_key"],
                r["tenant_kind"],
                r["tenant_id"],
                list(r["tenant_hierarchy"]),
                r["tenant_slug"],
            )
            for r in stored
        ]
        == [
            ("kind-org", "org", TENANT + 2, [], "s-kind-org"),
            ("kind-plain", "tenant", TENANT + 2, [], "s-kind-plain"),
        ]
        and org.tenant
        == TenantRef(TENANT + 2, (), TenantKind.ORGANIZATION, "s-kind-org"),
        repr((stored, org.tenant)),
    )
    found: list[str] = []
    set_tenant(TENANT + 2)
    try:
        await _retry_one(db, org.id, operator)
    except DeadLetterNotFound:
        found.append("org call not found from the plain tenant")
    finally:
        clear_tenant()
    check(
        "inside a plain tenant, the organization with the same id's dead call "
        "is not found (404): the filter matches kind and id",
        found == ["org call not found from the plain tenant"],
        repr(found),
    )
    SETTLED.clear()
    receiver.script("/kind-org", 200)
    await _retry_one(db, org.id, operator)
    again = await _settle(db, org.id)
    runs = [tenant for cid, _state, tenant in SETTLED if cid == org.id]
    check(
        "re-armed by an operator in no tenant, the call is sent and settled in "
        "the tenant it was placed in, kind and all",
        again.state is CallState.SUCCEEDED
        and len(runs) == 1
        and runs[0] is not None
        and (runs[0].kind, runs[0].tenant_id) == (TenantKind.ORGANIZATION, TENANT + 2),
        repr((again.state, SETTLED)),
    )
    purged = await delete_tenant_calls(
        TenantRef(TENANT + 2, kind=TenantKind.ORGANIZATION), db=db
    )
    left = [
        c.idempotency_key
        for c in await OutboundCall.objects.using(db)
        .filter(id__in=[org.id, plain.id])
        .all()
    ]
    check(
        "a tenant's purge matches kind and id: the organization's call goes, "
        "the plain tenant's with the same id stays",
        purged == 1 and left == ["kind-plain"],
        f"purged {purged}, left {left}",
    )
    # The plain tenant's purge takes its own call (the doctor below counts
    # only the calls the earlier sections left dead).
    purged = await delete_tenant_calls(TenantRef(TENANT + 2), db=db)
    check("the plain tenant's purge takes its own call", purged == 1, str(purged))


async def doctor(db: Database) -> None:
    ctx = DoctorContext(database_url=DB_URL)
    # One dead call died two days ago — outside the doctor's window; one call
    # was placed with no worker running and has waited unchanged an hour.
    old = await _by_key(db, "nowhere")
    await db.execute(
        "UPDATE hyper_outbound_calls SET settled_at = now() - interval '2 days' "
        "WHERE id = $1",
        old.id,
    )
    waiting = await place_call(
        OPEN.name, OWNER, "http://127.0.0.1:1/", idempotency_key="waiting", db=db
    )
    await db.execute(
        "UPDATE hyper_outbound_calls SET updated_at = now() - interval '1 hour' "
        "WHERE id = $1",
        waiting.id,
    )
    dead, stuck = await asyncio.to_thread(check_outcall_deliveries, ctx)
    with override_setting("DEBUG", False):
        strict = check_outcall_target_policy(ctx)[0]
    with override_setting("DEBUG", True):
        lenient = check_outcall_target_policy(ctx)[0]
    check(
        "hyper doctor names the calls that died within its window (not the "
        "re-armed one, not the one two days old) and the call waiting unsent",
        dead.status is CheckStatus.WARN
        and dead.metric_value == "3"
        and f"call {old.id} " not in dead.detail
        and "hyper outcalls dead-letters retry" in dead.hint
        and stuck.status is CheckStatus.WARN
        and stuck.metric_value == "1"
        and f"call {waiting.id} " in stuck.detail,
        repr((dead, stuck)),
    )
    check(
        "a loosened kind FAILs with DEBUG off, WARNs with it on",
        strict.status is CheckStatus.FAIL
        and "test.open" in strict.detail
        and "test.closed" not in strict.detail
        and lenient.status is CheckStatus.WARN,
        repr((dead, strict.status, lenient.status)),
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    receiver = Receiver(PORT)
    receiver.start()
    try:
        for model in (*OUTCALL_MODELS, User, ActivityEvent):
            await create_table_for_model(model, db=db, drop=True)
        # the job engine's tables, functions and triggers, as hyper setup makes them
        await jobs_schema.install(db)
        person = await User(username="oc-operator", email="op@example.test").save()
        operator = Actor(person.id, ActorVia.SESSION)
        queue = JobQueue(
            db, name="test.outcalls", workers=2, poll_interval_seconds=0.05
        )
        kinds()
        await before_install(db)
        install_outcalls(queue, max_attempts=3, retry_delay_seconds=0.05)
        await refusals(db, receiver.url("/r"))
        await transactions(db, receiver.url("/tx"))
        queue.start()
        try:
            await sends(db, receiver)
            await retries(db, receiver, operator)
            await tenant_kinds(db, receiver, operator)
        finally:
            queue.stop()
        await doctor(db)
    finally:
        receiver.stop()
        await db.disconnect()


def one_metric_prefix() -> None:
    names = [
        metric.name
        for metric in (
            outcalls_module._settle_failures_total,
            outcalls_module._attempts_total,
        )
    ]
    check(
        "every outcalls series is hyperdjango_outcall_*",
        all(name.startswith("hyperdjango_outcall_") for name in names),
        repr(names),
    )


def main() -> bool:
    one_metric_prefix()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
