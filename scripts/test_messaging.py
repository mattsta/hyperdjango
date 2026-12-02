#!/usr/bin/env python3
# hyper-test: db_isolated
"""Messaging: contact methods, verification, and deliveries that are sent at
least once and never lost (``hyperdjango.messaging``, plan row B8, I8).

Over a real database and a started durable queue, with a fault-injecting
provider (``hyperdjango.testkit.fake_channel``):

* a contact method is normalised or refused by its channel, one row per
  (user, channel, address); a message to an unverified one is refused;
* verification: the code arrives through the channel, a wrong code spends a
  try, the right one verifies, an expired code or spent tries refuse even the
  right one, and the code is stored only as an HMAC;
* at most CODE_SENDS_PER_WINDOW codes an hour go to one address (429 past
  it), and two requested at once are serialised — the code of the message
  sent last is the one that confirms (B21);
* a delivery is sent once per idempotency key however often it is sent;
  inside a transaction that rolls back it is never sent; it records its
  tenant's kind beside the id (an organization and a plain tenant sharing
  an id stay apart), and the table refuses an id with no kind;
* faults: RETRY, a timeout (a provider that never answers) and an adapter
  that raises are each an attempt row and a retry after the queue's backoff,
  then SENT; PERMANENT is dead after one attempt; retries spent is dead with
  the last reason;
* a failure of OUR OWN after the provider accepted it (a database error) is
  retried and sent again — at least once, never left sending (B17);
* a message's text is encrypted at rest (it may hold a verification code or
  one-time links) and cleared once the delivery is sent (B22);
* a receipt moves a SENT delivery to DELIVERED (or FAILED); an unknown
  provider id matches nothing; the provider's signed delivery callback at
  ``/messaging/receipts/{channel}/{provider}`` records them, and an unsigned
  one is the 401, counted ``refused``, recording nothing;
* a dead letter keeps its (encrypted) body, is listed by ``dead_letters``
  and sent again by ``retry_dead_letters`` from a fresh attempt budget;
* a channel with two providers: one that refuses hands the message to the
  next in the SAME attempt (a row per provider), and the delivery records the
  provider that sent it; MESSAGE_PROVIDER_ORDER decides who is tried first;
  a provider failing MESSAGE_PROVIDER_FAILURES times in a row leaves rotation
  and the next send skips it; refused by every provider is dead, with every
  provider's reason.

Peak RSS: 160 MB measured.
"""

import asyncio
import threading
from datetime import timedelta

from hyperdjango import messaging
from hyperdjango.app import HyperApp
from hyperdjango.audit import SYSTEM_ACTOR
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, set_db
from hyperdjango.db import IntegrityError
from hyperdjango.deadletters import Refusal
from hyperdjango.jobs import schema as jobs_schema
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.messaging import (
    CODE_MAX_TRIES,
    CODE_SENDS_PER_WINDOW,
    CONTACTS_PER_USER_MAX,
    AttemptOutcome,
    ContactMethod,
    ContactRefused,
    DeliveryState,
    MessageAttempt,
    MessageDeadLetters,
    MessageDelivery,
    VerificationThrottled,
    _receipts_total,
    add_contact,
    confirm_verification,
    install_messaging,
    mount_receipt_routes,
    provider_healthy,
    record_receipt,
    register_channel,
    send_message,
    start_verification,
)
from hyperdjango.models import create_table_for_model
from hyperdjango.native import fast_json_dumps
from hyperdjango.native._crypto import hmac_sha256_hex, signing_key
from hyperdjango.request import Request
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import TenantKind, tenant_context
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.fake_channel import FakeChannel

DB_URL = isolated_database_url()
MAX_ATTEMPTS = 3
WAIT = 30.0
FAKE = FakeChannel()


async def _delivery(key: str) -> MessageDelivery:
    found = await MessageDelivery.objects.filter(idempotency_key=key).first()
    assert found is not None, key
    return found


async def _settled(key: str) -> MessageDelivery:
    async def done() -> bool:
        row = await _delivery(key)
        return row.state in (DeliveryState.SENT, DeliveryState.DEAD_LETTERED)

    await await_until(done, WAIT, desc=f"delivery {key} settled")
    return await _delivery(key)


async def _outcomes(delivery_id: int) -> list[AttemptOutcome]:
    rows = (
        await MessageAttempt.objects.filter(delivery_id=delivery_id).order_by("n").all()
    )
    return [r.outcome for r in rows]


async def _verified_contact(user: User, address: str, db: Database) -> ContactMethod:
    contact = await add_contact(user.id, "fake", address, db=db)
    await start_verification(contact.id, db=db)
    await await_until(lambda: FAKE.sent_to(address), WAIT, desc="code sent")
    code = FAKE.sent_to(address)[-1].body.split(" is ")[1][:6]
    assert await confirm_verification(contact.id, code, db=db)
    found = await ContactMethod.objects.filter(id=contact.id).first()
    assert found is not None
    return found


async def test_contacts(user: User, db: Database) -> None:
    print("\n── Contact methods ──")
    try:
        await add_contact(user.id, "email", "not an address", db=db)
    except ContactRefused:
        refused = True
    else:
        refused = False
    first = await add_contact(user.id, "email", "ana@example.test", db=db)
    again = await add_contact(user.id, "email", "ana@example.test", db=db)
    check(
        "a channel refuses an address it cannot use; one row per address",
        refused and first.id == again.id and not first.verified,
    )
    try:
        await send_message(
            first,
            purpose="t",
            subject="s",
            body="b",
            idempotency_key="unverified-1",
            db=db,
        )
    except ContactRefused:
        unverified = True
    else:
        unverified = False
    check("a message to an unverified contact is refused", unverified)
    many = User(username="msg-many", email="many@example.test")
    await many.save()
    for n in range(CONTACTS_PER_USER_MAX):
        await add_contact(many.id, "email", f"m{n}@example.test", db=db)
    again_held = await add_contact(many.id, "email", "m0@example.test", db=db)
    try:
        await add_contact(many.id, "email", "one-more@example.test", db=db)
    except ContactRefused:
        capped = True
    else:
        capped = False
    held = await ContactMethod.objects.filter(user_id=many.id).count()
    check(
        f"a person holds at most {CONTACTS_PER_USER_MAX} contact methods: one "
        "more is refused (an address already held is still answered)",
        capped
        and held == CONTACTS_PER_USER_MAX
        and again_held.address == "m0@example.test",
        f"capped={capped} held={held}",
    )


async def test_verification(user: User, db: Database) -> None:
    print("\n── Verification ──")
    contact = await add_contact(user.id, "fake", "+15550100", db=db)
    await start_verification(contact.id, db=db)
    await await_until(lambda: FAKE.sent_to("+15550100"), WAIT, desc="code sent")
    message = FAKE.sent_to("+15550100")[-1]
    code = message.body.split(" is ")[1][:6]
    stored = await ContactMethod.objects.filter(id=contact.id).first()
    assert stored is not None
    check(
        "the code arrives through the channel and is stored only as its HMAC",
        len(code) == 6
        and code.isdigit()
        and stored.code_hash
        == hmac_sha256_hex(
            signing_key(get_setting("SECRET_KEY")), f"{contact.id}:{code}".encode()
        ),
        message.body,
    )
    wrong = "000000" if code != "000000" else "111111"
    no = await confirm_verification(contact.id, wrong, db=db)
    yes = await confirm_verification(contact.id, code, db=db)
    after = await ContactMethod.objects.filter(id=contact.id).first()
    assert after is not None
    check(
        "a wrong code is refused, the right one verifies",
        not no and yes and after.verified,
        repr(after),
    )
    reused = await confirm_verification(contact.id, code, db=db)
    check("a used code does not work again", not reused)
    late = await add_contact(user.id, "fake", "+15550101", db=db)
    await start_verification(late.id, at=utc_now() - timedelta(minutes=11), db=db)
    await await_until(lambda: FAKE.sent_to("+15550101"), WAIT, desc="late code sent")
    late_code = FAKE.sent_to("+15550101")[-1].body.split(" is ")[1][:6]
    check(
        "an expired code is refused",
        not await confirm_verification(late.id, late_code, db=db),
    )
    spent = await add_contact(user.id, "fake", "+15550102", db=db)
    await start_verification(spent.id, db=db)
    await await_until(lambda: FAKE.sent_to("+15550102"), WAIT, desc="third code sent")
    spent_code = FAKE.sent_to("+15550102")[-1].body.split(" is ")[1][:6]
    bad = "000000" if spent_code != "000000" else "111111"
    for _ in range(CODE_MAX_TRIES):
        await confirm_verification(spent.id, bad, db=db)
    check(
        f"after {CODE_MAX_TRIES} wrong tries even the right code is refused",
        not await confirm_verification(spent.id, spent_code, db=db),
    )


async def test_verification_bounds(user: User, db: Database) -> None:
    print("\n── Verification sends are bounded and serialised (B21) ──")
    capped = await add_contact(user.id, "fake", "+15550110", db=db)
    for _ in range(CODE_SENDS_PER_WINDOW):
        await start_verification(capped.id, db=db)
    try:
        await start_verification(capped.id, db=db)
    except VerificationThrottled:
        throttled = True
    else:
        throttled = False
    check(f"{CODE_SENDS_PER_WINDOW} codes an hour to one address, then 429", throttled)

    raced = await add_contact(user.id, "fake", "+15550111", db=db)

    def one() -> None:
        asyncio.run(start_verification(raced.id, db=db))

    threads = [threading.Thread(target=one) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        await asyncio.to_thread(thread.join)
    await await_until(
        lambda: len(FAKE.sent_to("+15550111")) == 2, WAIT, desc="both codes sent"
    )
    latest = next(
        r for r in FAKE.sent_to("+15550111") if r.idempotency_key.endswith(":2")
    )
    code = latest.body.split(" is ")[1][:6]
    check(
        "two at once are one after the other: the code of the message sent last confirms",
        await confirm_verification(raced.id, code, db=db),
        repr([r.idempotency_key for r in FAKE.sent_to("+15550111")]),
    )


async def test_sending(user: User, db: Database) -> None:
    print("\n── Sending ──")
    contact = await _verified_contact(user, "+15550200", db)
    delivery = await send_message(
        contact, purpose="t", subject="s", body="hello", idempotency_key="k-ok", db=db
    )
    twice = await send_message(
        contact, purpose="t", subject="s", body="hello", idempotency_key="k-ok", db=db
    )
    sent = await _settled("k-ok")
    check(
        "SENT with the provider's id, one attempt",
        sent.state is DeliveryState.SENT
        and sent.provider_message_id.startswith("fake-")
        and await _outcomes(sent.id) == [AttemptOutcome.SENT],
        repr(sent),
    )
    check(
        "one delivery per idempotency key: sent once",
        twice.id == delivery.id
        and len([r for r in FAKE.sent if r.idempotency_key == "k-ok"]) == 1,
    )
    # install_messaging(retry_delay_seconds=0.05): every send job's first retry is
    # 50 ms, stored as given, not rounded up to a whole second.
    delays = await db.query(
        "SELECT DISTINCT retry_delay_seconds FROM jorb WHERE job_name = $1",
        "hyperdjango.messaging_jobs.DeliverMessage",
    )
    check(
        "the send jobs carry the fractional retry delay messaging was installed with",
        [row["retry_delay_seconds"] for row in delays] == [0.05],
        repr(delays),
    )
    try:
        async with db.transaction():
            await send_message(
                contact,
                purpose="t",
                subject="s",
                body="x",
                idempotency_key="k-rolled",
                db=db,
            )
            raise LookupError("roll back")
    except LookupError:
        pass
    check(
        "inside a transaction that rolls back: no delivery, nothing sent",
        not await MessageDelivery.objects.filter(idempotency_key="k-rolled").exists()
        and not [r for r in FAKE.sent if r.idempotency_key == "k-rolled"],
    )


async def test_tenant_kinds(user: User, db: Database) -> None:
    """One id, two id spaces: a delivery records its tenant's kind beside
    its id, and the table refuses an id with no kind."""
    print("\n── Tenant kinds ──")
    contact = await _verified_contact(user, "+15550210", db)
    with tenant_context(31, kind=TenantKind.ORGANIZATION):
        await send_message(
            contact, purpose="t", subject="s", body="o", idempotency_key="k-org", db=db
        )
    with tenant_context(31):
        await send_message(
            contact,
            purpose="t",
            subject="s",
            body="p",
            idempotency_key="k-plain",
            db=db,
        )
    stored = {
        row["idempotency_key"]: (row["tenant_kind"], row["tenant_id"])
        for row in await db.query(
            "SELECT idempotency_key, tenant_kind, tenant_id "
            "FROM hyper_message_deliveries WHERE idempotency_key = ANY($1)",
            ["k-org", "k-plain"],
        )
    }
    check(
        "the writer stores the active tenant's kind beside its id",
        stored == {"k-org": ("org", 31), "k-plain": ("tenant", 31)},
        repr(stored),
    )
    org_keys = [
        d.idempotency_key
        for d in await MessageDelivery.objects.filter(
            tenant_kind=TenantKind.ORGANIZATION, tenant_id=31
        ).all()
    ]
    check(
        "a filter by kind and id sees only the organization's delivery, not "
        "the plain tenant's with the same id",
        org_keys == ["k-org"],
        repr(org_keys),
    )
    refused = False
    try:
        await db.execute(
            "UPDATE hyper_message_deliveries SET tenant_kind = NULL "
            "WHERE idempotency_key = 'k-org'"
        )
    except IntegrityError as exc:
        refused = "tenant_pair" in str(exc)
    check("an id with no kind is refused by the table's CHECK", refused)
    await _settled("k-org")
    await _settled("k-plain")


async def test_faults(user: User, db: Database) -> None:
    print("\n── Faults ──")
    cases = (
        (
            "+15550301",
            ("retry", "retry", "ok"),
            DeliveryState.SENT,
            [AttemptOutcome.RETRY, AttemptOutcome.RETRY, AttemptOutcome.SENT],
        ),
        (
            "+15550302",
            ("hang", "ok"),
            DeliveryState.SENT,
            [AttemptOutcome.TIMEOUT, AttemptOutcome.SENT],
        ),
        (
            "+15550303",
            ("raise", "ok"),
            DeliveryState.SENT,
            [AttemptOutcome.ERROR, AttemptOutcome.SENT],
        ),
        (
            "+15550304",
            ("permanent",),
            DeliveryState.DEAD_LETTERED,
            [AttemptOutcome.PERMANENT],
        ),
        (
            "+15550305",
            ("retry", "retry", "retry", "ok"),
            DeliveryState.DEAD_LETTERED,
            [AttemptOutcome.RETRY] * MAX_ATTEMPTS,
        ),
    )
    for address, modes, state, outcomes in cases:
        contact = await _verified_contact(user, address, db)
        FAKE.script(address, *modes)
        key = f"fault-{address}"
        await send_message(
            contact, purpose="t", subject="s", body="b", idempotency_key=key, db=db
        )
        row = await _settled(key)
        check(
            f"{' → '.join(modes)}: {state.value}, attempts {[o.value for o in outcomes]}",
            row.state is state
            and await _outcomes(row.id) == outcomes
            and (state is DeliveryState.SENT or row.last_error != ""),
            repr((row, await _outcomes(row.id))),
        )


async def test_our_own_failure(user: User, db: Database) -> None:
    print("\n── A failure of ours after the provider accepted it (B17) ──")
    contact = await _verified_contact(user, "+15550400", db)
    real = messaging.utc_now
    tripped = threading.Event()

    def fails_once():
        # Stands in for any database error after the send: the first clock
        # read the send task makes after the provider answered raises.
        if not tripped.is_set():
            tripped.set()
            raise ConnectionError("database went away")
        return real()

    # The module attribute is what the send task reads at call time; the
    # test swaps it for one call and restores it.
    messaging.utc_now = fails_once
    try:
        await send_message(
            contact, purpose="t", subject="s", body="b", idempotency_key="k-ours", db=db
        )
        row = await _settled("k-ours")
    finally:
        messaging.utc_now = real
    check(
        "retried, sent again (at least once), SENT — never left sending",
        tripped.is_set()
        and row.state is DeliveryState.SENT
        and row.attempts == 2
        and len([r for r in FAKE.sent if r.idempotency_key == "k-ours"]) == 2,
        repr((row, [r.idempotency_key for r in FAKE.sent_to("+15550400")])),
    )


async def test_body_at_rest(user: User, db: Database) -> None:
    print("\n── A message's text is encrypted at rest and cleared once sent (B22) ──")
    contact = await _verified_contact(user, "+15550500", db)
    secret = "your code is 424242 and the link is /l/sekrit"
    async with db.transaction():
        made = await send_message(
            contact,
            purpose="t",
            subject="s",
            body=secret,
            idempotency_key="k-secret",
            db=db,
        )
        stored = await db.query_val(
            "SELECT body FROM hyper_message_deliveries WHERE id = $1", made.id
        )
    check(
        "the column holds ciphertext, not the text",
        isinstance(stored, str)
        and stored != ""
        and "424242" not in stored
        and "sekrit" not in stored,
        repr(stored)[:120],
    )
    sent = await _settled("k-secret")
    raw = await db.query_val(
        "SELECT body FROM hyper_message_deliveries WHERE id = $1", sent.id
    )
    delivered = [r.body for r in FAKE.sent if r.idempotency_key == "k-secret"]
    check(
        "the provider got the text; once SENT the stored body is empty",
        delivered == [secret] and sent.body == "" and "424242" not in str(raw),
        repr((delivered, sent.body, str(raw)[:60])),
    )


async def test_receipts(db: Database) -> None:
    print("\n── Receipts ──")
    _tel_metrics.enable()

    def counted(result: str) -> int:
        return _receipts_total.value(("fake", result)) or 0

    before = {r: counted(r) for r in ("delivered", "failed", "unmatched")}
    sent = await _delivery("k-ok")
    hit = await record_receipt("fake", sent.provider_message_id, delivered=True, db=db)
    miss = await record_receipt("fake", "fake-nothing", delivered=True, db=db)
    after = await _delivery("k-ok")
    check(
        "a receipt moves SENT to DELIVERED; an unknown id matches nothing",
        hit and not miss and after.state is DeliveryState.DELIVERED,
        repr(after),
    )
    lost = await _delivery("k-secret")
    failed = await record_receipt(
        "fake", lost.provider_message_id, delivered=False, db=db
    )
    gone = await _delivery("k-secret")
    check(
        "a receipt saying it never arrived moves SENT to FAILED; each receipt is "
        "counted once by its result — delivered, failed, unmatched (row C45)",
        failed
        and gone.state is DeliveryState.FAILED
        and {r: counted(r) - before[r] for r in before}
        == {"delivered": 1, "failed": 1, "unmatched": 1},
        repr((gone.state, {r: counted(r) - before[r] for r in before})),
    )


RECEIPT_SECRET = "receipts-provider-secret"


async def test_receipt_route(user: User, db: Database) -> None:
    print("\n── The receipts route ──")
    _tel_metrics.enable()
    FAKE.inbound_secret = RECEIPT_SECRET
    app = HyperApp()
    prefix = mount_receipt_routes(app, db=db)
    contact = await _verified_contact(user, "+15550901", db)
    await send_message(
        contact, purpose="t", subject="s", body="b", idempotency_key="rcpt", db=db
    )
    sent = await _settled("rcpt")

    async def post(payload: dict[str, list[dict[str, object]]], signed: bool):
        body = fast_json_dumps(payload)
        headers = {"content-type": "application/json"}
        if signed:
            headers["x-fake-signature"] = hmac_sha256_hex(
                signing_key(RECEIPT_SECRET), body
            )
        return await app.handle(
            Request(
                method="POST",
                path=f"{prefix}/fake/fake",
                headers=headers,
                query_string="",
                body=body,
            )
        )

    refused_before = _receipts_total.value(("fake", "refused")) or 0
    forged = await post(
        {"receipts": [{"id": sent.provider_message_id, "delivered": True}]}, False
    )
    still = await _delivery("rcpt")
    check(
        "an unsigned receipt callback is the 401, counted refused, recording nothing",
        forged.status == 401
        and still.state is DeliveryState.SENT
        and (_receipts_total.value(("fake", "refused")) or 0) == refused_before + 1,
        repr((forged.status, still.state)),
    )
    answered = await post(
        {
            "receipts": [
                {"id": sent.provider_message_id, "delivered": True},
                {"id": "fake-none", "delivered": True},
            ]
        },
        True,
    )
    after = await _delivery("rcpt")
    check(
        "a signed callback records each receipt: SENT -> DELIVERED, an unknown id "
        "unmatched",
        answered.status == 200
        and after.state is DeliveryState.DELIVERED
        and b'"matched":true' in answered.body
        and b'"matched":false' in answered.body,
        repr((answered.status, answered.body, after.state)),
    )
    missing = await app.handle(
        Request(
            method="POST",
            path=f"{prefix}/nosuch/fake",
            headers={},
            query_string="",
            body=b"{}",
        )
    )
    check("a channel that is not installed is the 404", missing.status == 404)


async def test_dead_letter_retry(user: User, db: Database) -> None:
    print("\n── Dead letters: listed, retried ──")
    dead = await _delivery("fault-+15550304")
    letters = MessageDeadLetters(db)
    listed = [d.id for d in await letters.list(of="fake")]
    check(
        "a dead letter keeps its body and is listed",
        dead.state is DeliveryState.DEAD_LETTERED
        and dead.body == "b"
        and dead.id in listed,
        repr((dead.state, dead.body, listed)),
    )
    requeued = (await letters.retry([dead.id], actor=SYSTEM_ACTOR)).taken
    again = await _settled("fault-+15550304")
    check(
        "a retry sends it again from a fresh budget: SENT",
        requeued == (dead.id,) and again.state is DeliveryState.SENT,
        repr((requeued, again.state, again.attempts)),
    )
    check(
        "a delivery that is not dead-lettered is not retried",
        (await letters.retry([dead.id], actor=SYSTEM_ACTOR)).refused[0].reason
        is Refusal.NOT_DEAD_LETTERED,
    )


DUO_A = FakeChannel(name="duo", provider="a")
DUO_B = FakeChannel(name="duo", provider="b")
TRIO_X = FakeChannel(name="trio", provider="x")
TRIO_Y = FakeChannel(name="trio", provider="y")


async def _tries(delivery_id: int) -> list[tuple[int, str, str]]:
    rows = (
        await MessageAttempt.objects.filter(delivery_id=delivery_id)
        .order_by("n", "id")
        .values("n", "provider", "outcome")
        .all()
    )
    return [(int(r["n"]), str(r["provider"]), str(r["outcome"])) for r in rows]


async def _duo_contact(user: User, address: str, db: Database) -> ContactMethod:
    return await _verified_on("duo", (DUO_A, DUO_B), user, address, db)


async def _verified_on(
    channel: str,
    providers: tuple[FakeChannel, ...],
    user: User,
    address: str,
    db: Database,
) -> ContactMethod:
    contact = await add_contact(user.id, channel, address, db=db)
    await start_verification(contact.id, db=db)

    def code_sent() -> list:
        for provider in providers:
            if provider.sent_to(address):
                return provider.sent_to(address)
        return []

    await await_until(code_sent, WAIT, desc="duo code sent")
    code = code_sent()[-1].body.split(" is ")[1][:6]
    assert await confirm_verification(contact.id, code, db=db)
    found = await ContactMethod.objects.filter(id=contact.id).first()
    assert found is not None
    return found


async def _send(contact: ContactMethod, key: str, db: Database) -> MessageDelivery:
    await send_message(
        contact, purpose="t", subject="s", body="b", idempotency_key=key, db=db
    )
    return await _settled(key)


async def test_providers(user: User, db: Database) -> None:
    print("\n── Providers: order, failover, health ──")
    contact = await _duo_contact(user, "+15550901", db)

    DUO_A.script("+15550901", "permanent")
    row = await _send(contact, "duo-failover", db)
    check(
        "a provider that refuses hands the message to the next in the same "
        "attempt; the delivery names who sent it",
        row.state is DeliveryState.SENT
        and row.provider == "b"
        and await _tries(row.id) == [(1, "a", "permanent"), (1, "b", "sent")],
        repr((row, await _tries(row.id))),
    )

    with override_setting("MESSAGE_PROVIDER_ORDER", {"duo": ["b", "a"]}):
        row = await _send(contact, "duo-order", db)
    check(
        "MESSAGE_PROVIDER_ORDER decides who is tried first",
        row.provider == "b" and await _tries(row.id) == [(1, "b", "sent")],
        repr(await _tries(row.id)),
    )

    with override_setting("MESSAGE_PROVIDER_FAILURES", 2):
        DUO_A.script("+15550901", "permanent", "permanent")
        first = await _send(contact, "duo-health-1", db)
        second = await _send(contact, "duo-health-2", db)
        skipped = await _send(contact, "duo-health-3", db)
    check(
        "a provider failing MESSAGE_PROVIDER_FAILURES times in a row leaves "
        "rotation; the next send skips it",
        first.provider == "b"
        and second.provider == "b"
        and not provider_healthy("duo", "a")
        and await _tries(skipped.id) == [(1, "b", "sent")],
        repr((await _tries(second.id), await _tries(skipped.id))),
    )

    trio = await _verified_on("trio", (TRIO_X, TRIO_Y), user, "+15550902", db)
    TRIO_X.script("+15550902", "permanent")
    TRIO_Y.script("+15550902", "permanent")
    dead = await _send(trio, "trio-dead", db)
    check(
        "refused by every provider is dead, with every provider's reason",
        dead.state is DeliveryState.DEAD_LETTERED
        and "x:" in dead.last_error
        and "y:" in dead.last_error
        and await _tries(dead.id) == [(1, "x", "permanent"), (1, "y", "permanent")],
        repr((dead.last_error, await _tries(dead.id))),
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    for model in (
        User,
        ContactMethod,
        MessageDelivery,
        MessageAttempt,
    ):
        await create_table_for_model(model, db=db, drop=True)
    # the job engine's tables, functions and triggers, as hyper setup makes them
    await jobs_schema.install(db)
    user = User(username="msg-ana", email="ana@example.test")
    await user.save()
    register_channel(FAKE)
    register_channel(DUO_A)
    register_channel(DUO_B)
    register_channel(TRIO_X)
    register_channel(TRIO_Y)
    queue = JobQueue(db, name="messaging-test", workers=2, poll_interval_seconds=0.05)
    install_messaging(
        queue, max_attempts=MAX_ATTEMPTS, retry_delay_seconds=0.05, timeout_seconds=0.5
    )
    queue.start()
    try:
        await test_contacts(user, db)
        await test_verification(user, db)
        await test_verification_bounds(user, db)
        await test_sending(user, db)
        await test_tenant_kinds(user, db)
        await test_faults(user, db)
        await test_our_own_failure(user, db)
        await test_body_at_rest(user, db)
        await test_receipts(db)
        await test_receipt_route(user, db)
        await test_dead_letter_retry(user, db)
        await test_providers(user, db)
    finally:
        queue.stop()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
