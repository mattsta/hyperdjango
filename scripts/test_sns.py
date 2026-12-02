#!/usr/bin/env python3
# hyper-test: db_isolated
"""Amazon SNS messages, verified, and subscriptions confirmed (``hyperdjango.sns``).

With a self-signed RSA certificate served from a loopback receiver (the
development settings trust it: ``SNS_TRUSTED_HOSTS``, ``SNS_ALLOW_HTTP``,
``SNS_ALLOWED_PRIVATE_NETWORKS``) standing in for SNS's:

* a message that is not one is refused by name (not an object, an unknown
  Type, a field its type signs missing);
* the canonical text is SNS's: signed fields in AWS's order, ``Subject``
  only when present, per type;
* a message signed with SHA-1 (SignatureVersion 1) and with SHA-256 (2)
  verifies; a changed Message, a dropped Subject, a version that is not 1
  or 2, a signature that is not base64, a certificate URL not at a trusted
  host or not a ``.pem``, a certificate outside its validity window — each
  is ``SnsSignatureInvalid``;
* SNS's own hosts (``sns.<region>.amazonaws.com``, ``.cn``) are trusted
  over https; another host, or http without the development setting, is
  not;
* a certificate is fetched once per thread and held;
* a certificate host answering 5xx is ``SnsCertificateUnavailable`` (503,
  which SNS retries — no forgery); a 404 or a body that is no certificate is
  still ``SnsSignatureInvalid`` (row C42);
* ``confirm`` places the SubscribeURL visit as a platform outbound call
  (GET, once per message) and the queue's workers make it; a notification
  is not confirmed, an untrusted SubscribeURL is refused.

Peak RSS: 170 MB measured (one key pair; small bodies).
"""

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango.audit import EntityRef  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.jobs import schema as jobs_schema  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.models import create_table_for_model  # noqa: E402
from hyperdjango.outcalls import OUTCALL_MODELS, install_outcalls  # noqa: E402
from hyperdjango.sns import (  # noqa: E402
    SnsCertificateUnavailable,
    SnsMessage,
    SnsRefused,
    SnsSignatureInvalid,
    canonical,
    checked_url,
    confirm,
    verify,
)
from hyperdjango.testkit import (  # noqa: E402
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.sns_signer import SnsSigner  # noqa: E402
from hyperdjango.testkit.webhook_receiver import Answer, Receiver  # noqa: E402

DB_URL = isolated_database_url()
PORT = TEST_PORTS["sns_receiver"]
HOST = f"127.0.0.1:{PORT}"
CERT = f"http://{HOST}/SimpleNotificationService-test.pem"
# timing-window: the longest the queue's workers may take to make the
# confirmation visit; the wait ends at the first request the receiver records.
SETTLE_SECONDS = 30.0

NOW = datetime.now(UTC)
SIGNER = SnsSigner.generate()
PEM = SIGNER.pem


def signed(fields: dict[str, str], version: str = "2", cert: str = CERT) -> dict:
    return SIGNER.signed(fields, cert_url=cert, version=version)


NOTIFICATION = {
    "Type": "Notification",
    "MessageId": "22b80b92-fdea-4c2c-8f9d-bdfb0c7bf324",
    "TopicArn": "arn:aws:sns:us-east-1:123456789012:pager",
    "Subject": "ALARM: high CPU",
    "Message": '{"AlarmName": "high-cpu", "NewStateValue": "ALARM"}',
    "Timestamp": "2026-11-02T10:00:00.000Z",
    "UnsubscribeURL": f"http://{HOST}/unsubscribe",
}
CONFIRMATION = {
    "Type": "SubscriptionConfirmation",
    "MessageId": "165545c9-2a5c-472c-8df2-7ff2be2b3b1b",
    "Token": "2336412f37fb687f5d51e6e241d09c805a5a57b30d712f794cc5f6a988666d92768dd60a",
    "TopicArn": "arn:aws:sns:us-east-1:123456789012:pager",
    "Message": "You have chosen to subscribe to the topic …",
    "SubscribeURL": f"http://{HOST}/confirm?Token=2336",
    "Timestamp": "2026-11-02T09:59:00.000Z",
}


def reading() -> None:
    refused = []
    for doc in (
        [1],
        {"Type": "Shout"},
        {"Type": "Notification", "MessageId": "x"},
    ):
        try:
            SnsMessage.from_json(doc)
        except SnsRefused as exc:
            refused.append(str(exc))
    check(
        "not an object, an unknown Type, missing signed fields: refused by name",
        len(refused) == 3 and "TopicArn" in refused[2],
        repr(refused),
    )
    note = SnsMessage.from_json(
        {
            **NOTIFICATION,
            "Signature": "",
            "SignatureVersion": "2",
            "SigningCertURL": CERT,
        }
    )
    bare = SnsMessage.from_json(
        {k: v for k, v in NOTIFICATION.items() if k != "Subject"}
        | {"Signature": "", "SignatureVersion": "2", "SigningCertURL": CERT}
    )
    sub = SnsMessage.from_json(
        {
            **CONFIRMATION,
            "Signature": "",
            "SignatureVersion": "1",
            "SigningCertURL": CERT,
        }
    )
    check(
        "the canonical text: signed fields in AWS's order, Subject only when present",
        canonical(note).decode()
        == "".join(
            f"{name}\n{NOTIFICATION[name]}\n"
            for name in ("Message", "MessageId", "Subject", "Timestamp", "TopicArn")
        )
        + "Type\nNotification\n"
        and b"Subject" not in canonical(bare)
        and canonical(sub).decode().startswith("Message\n")
        and "\nSubscribeURL\n" in canonical(sub).decode()
        and canonical(sub).decode().endswith("Type\nSubscriptionConfirmation\n"),
        canonical(note).decode(),
    )
    hosts = [
        "https://sns.us-east-1.amazonaws.com/SimpleNotificationService-1.pem",
        "https://sns.cn-north-1.amazonaws.com.cn/x.pem",
    ]
    refused_hosts = [
        "https://sns.us-east-1.amazonaws.com.evil.example/x.pem",
        "https://evil.example/x.pem",
        "http://sns.us-east-1.amazonaws.com/x.pem",
    ]
    ok = all(checked_url(u) == u for u in hosts)
    wrong = 0
    for url in refused_hosts:
        try:
            checked_url(url)
        except SnsSignatureInvalid:
            wrong += 1
    check(
        "SNS's own hosts over https are trusted; another host, or http, is not",
        ok and wrong == len(refused_hosts),
    )


async def _invalid(doc: dict, *, at: datetime | None = None) -> bool:
    try:
        await verify(SnsMessage.from_json(doc), at=at)
    except SnsSignatureInvalid:
        return True
    return False


async def verifying(receiver: Receiver) -> None:
    receiver.script("/SimpleNotificationService-test.pem", Answer(200, PEM))
    v2 = signed(NOTIFICATION, "2")
    v1 = signed(NOTIFICATION, "1")
    await verify(SnsMessage.from_json(v2))
    await verify(SnsMessage.from_json(v1))
    fetched = len(receiver.at("/SimpleNotificationService-test.pem"))
    check(
        "SHA-256 and SHA-1 signatures verify; the certificate is fetched once and held",
        fetched == 1,
        str(fetched),
    )
    no_subject = {k: v for k, v in v2.items() if k != "Subject"}
    cases = {
        "a changed Message": {**v2, "Message": "{}"},
        "a dropped Subject": no_subject,
        "SignatureVersion 3": {**v2, "SignatureVersion": "3"},
        "a signature that is not base64": {**v2, "Signature": "not base64!"},
        "an untrusted certificate host": signed(
            NOTIFICATION, cert="http://elsewhere.example/c.pem"
        ),
        "a certificate URL that is not a .pem": signed(
            NOTIFICATION, cert=f"http://{HOST}/c.txt"
        ),
    }
    results = {name: await _invalid(doc) for name, doc in cases.items()}
    expired = await _invalid(v2, at=NOW + timedelta(days=2))
    check(
        "each tampering, a wrong version or encoding, an untrusted or non-.pem "
        "certificate URL, an expired certificate: SnsSignatureInvalid",
        all(results.values()) and expired,
        repr((results, expired)),
    )


async def unavailable(receiver: Receiver) -> None:
    """Row C42: a certificate host that cannot answer now is not a forgery."""
    receiver.script("/down.pem", Answer(503, b"busy"))
    receiver.script("/gone.pem", Answer(404, b"no"))
    receiver.script("/junk.pem", Answer(200, b"not a certificate"))
    outcomes: dict[str, str] = {}
    for name in ("down", "gone", "junk"):
        doc = signed(NOTIFICATION, cert=f"http://{HOST}/{name}.pem")
        try:
            await verify(SnsMessage.from_json(doc))
        except SnsCertificateUnavailable:
            outcomes[name] = "unavailable"
        except SnsSignatureInvalid:
            outcomes[name] = "invalid"
        else:
            outcomes[name] = "verified"
    check(
        "a certificate host answering 5xx is SnsCertificateUnavailable (503, "
        "retried); one answering 404, or with a body that is no certificate, is "
        "still SnsSignatureInvalid (403)",
        outcomes == {"down": "unavailable", "gone": "invalid", "junk": "invalid"},
        repr(outcomes),
    )


async def confirming(db: Database, receiver: Receiver) -> None:
    queue = JobQueue(db, name="test.sns", workers=1, poll_interval_seconds=0.05)
    install_outcalls(queue, max_attempts=2, retry_delay_seconds=0.05)
    sub = SnsMessage.from_json(signed(CONFIRMATION))
    owner = EntityRef("integration_key", 1)
    first = await confirm(sub, owner, db=db)
    again = await confirm(sub, owner, db=db)
    note_refused = False
    try:
        await confirm(SnsMessage.from_json(signed(NOTIFICATION)), owner, db=db)
    except SnsRefused:
        note_refused = True
    untrusted = False
    try:
        await confirm(
            SnsMessage.from_json(
                signed({**CONFIRMATION, "SubscribeURL": "https://evil.example/confirm"})
            ),
            owner,
            db=db,
        )
    except SnsSignatureInvalid:
        untrusted = True
    queue.start()
    try:
        await await_until(
            lambda: bool(receiver.at("/confirm?Token=2336")),
            SETTLE_SECONDS,
            desc="the confirmation visit",
        )
    finally:
        queue.stop()
    visit = receiver.at("/confirm?Token=2336")[0]
    check(
        "confirm places the SubscribeURL visit once (GET), made by the workers; a "
        "notification is not confirmed; an untrusted SubscribeURL is refused",
        first.id == again.id
        and first.method == "GET"
        and visit.method == "GET"
        and note_refused
        and untrusted,
        repr((first.id, again.id, visit, note_refused, untrusted)),
    )


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    receiver = Receiver(PORT)
    receiver.start()
    try:
        for model in OUTCALL_MODELS:
            await create_table_for_model(model, db=db, drop=True)
        # the job engine's tables, functions and triggers, as hyper setup makes them
        await jobs_schema.install(db)
        with (
            override_setting("SNS_ALLOW_HTTP", True),
            override_setting("SNS_ALLOWED_PRIVATE_NETWORKS", ["127.0.0.1/32"]),
            override_setting("SNS_TRUSTED_HOSTS", [HOST]),
        ):
            await verifying(receiver)
            await unavailable(receiver)
            await confirming(db, receiver)
    finally:
        receiver.stop()
        await db.disconnect()


def main() -> bool:
    reading()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
