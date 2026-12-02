#!/usr/bin/env python3
# hyper-test: e2e
"""Amazon SNS and CloudWatch alarms, over the wire (plan row C8).

Against the running service, a test signer standing in for SNS (its
certificate served from a loopback receiver the server is told to trust:
``SNS_TRUSTED_HOSTS`` and the development pair), the integration key as the
endpoint URL's Basic password, as SNS sends it:

* the subscription's confirmation is 202 "confirming", and the server visits
  its SubscribeURL (a recorded platform outbound call);
* a CloudWatch alarm's ALARM notification is an alert keyed by the alarm's
  ARN, with an incident, summarised as alarm and reason; its OK resolves
  the alert and the incident;
* a notification whose signature does not verify — its Message changed
  after signing — is 403 and records nothing; one naming a certificate at an
  untrusted host is 403;
* a notification whose Message is plain text is one alert, named by its
  Subject;
* a delivery with no key is 401.

Usage:
    uv run hyper-test e2e_hyperpager_sns
"""

import base64
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    is_unified,
    service_app,
    service_seed,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402
from hyperdjango.testkit.sns_signer import SnsSigner  # noqa: E402
from hyperdjango.testkit.webhook_receiver import (  # noqa: E402
    LOOPBACK_NETWORK,
    Answer,
    Receiver,
)

PORT = TEST_PORTS["hyperpager_sns"]
RECEIVER_PORT = TEST_PORTS["hyperpager_sns_receiver"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
TOPIC = "arn:aws:sns:us-east-1:123456789012:pager"
ALARM_ARN = "arn:aws:cloudwatch:us-east-1:123456789012:alarm:checkout-5xx"
# timing-window: the longest the outbound queue may take to make the
# confirmation visit; the wait ends at the first visit the receiver records.
VISIT_WAIT_SECONDS = 30.0


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def _alarm(state: str, reason: str) -> str:
    return json.dumps(
        {
            "AlarmName": "checkout-5xx",
            "AlarmDescription": "5xx rate on checkout",
            "AWSAccountId": "123456789012",
            "NewStateValue": state,
            "NewStateReason": reason,
            "StateChangeTime": "2026-11-02T10:00:00.000+0000",
            "Region": "US East (N. Virginia)",
            "AlarmArn": ALARM_ARN,
            "OldStateValue": "OK" if state == "ALARM" else "ALARM",
            "Trigger": {"MetricName": "5XXError", "Namespace": "AWS/ApiGateway"},
        }
    )


def tour(base: str, receiver: Receiver, signer: SnsSigner) -> None:
    lead = sign_in(base, "maya")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "sns"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    auth = {
        "authorization": "Basic " + base64.b64encode(f"sns:{key}".encode()).decode(),
        "x-amz-sns-message-type": "Notification",
    }
    cert = receiver.url("/SimpleNotificationService-test.pem")
    # Every server thread fetches the certificate for itself (it is held per
    # thread), as it would from SNS: served, not scripted once.
    receiver.serve("/SimpleNotificationService-test.pem", Answer(200, signer.pem))
    sns = Session(base)

    def deliver(fields: dict[str, str], *, cert_url: str = cert, tamper: str = ""):
        body = signer.signed(fields, cert_url=cert_url)
        if tamper:
            body = {**body, "Message": tamper}
        return sns.post(
            "/v2/sns", json.dumps(body), content_type="text/plain", headers=auth
        )

    confirmation = deliver(
        {
            "Type": "SubscriptionConfirmation",
            "MessageId": "165545c9-2a5c-472c-8df2-7ff2be2b3b1b",
            "Token": "2336412f37fb",
            "TopicArn": TOPIC,
            "Message": "You have chosen to subscribe to the topic …",
            "SubscribeURL": receiver.url("/confirm?Token=2336412f37fb"),
            "Timestamp": "2026-11-02T09:59:00.000Z",
        }
    )
    confirmed = obj(confirmation.expect(202))
    wait_until(
        lambda: bool(receiver.at("/confirm?Token=2336412f37fb")),
        VISIT_WAIT_SECONDS,
        desc="the SubscribeURL visit",
    )
    check(
        "a subscription confirmation is 202 confirming; the server visits its SubscribeURL",
        field(confirmed, "status", str) == "confirming"
        and receiver.at("/confirm?Token=2336412f37fb")[0].method == "GET",
        confirmation.body[:200],
    )

    def notification(message_id: str, message: str, subject: str) -> dict[str, str]:
        return {
            "Type": "Notification",
            "MessageId": message_id,
            "TopicArn": TOPIC,
            "Subject": subject,
            "Message": message,
            "Timestamp": "2026-11-02T10:00:01.000Z",
        }

    deliver(
        notification("n-1", _alarm("ALARM", "Threshold Crossed: 7% > 5%"), "ALARM")
    ).expect(202)
    alerts = objs(
        lead.get(f"/api/alerts?dedup_key=cloudwatch.{ALARM_ARN}", IN_ACME).expect(200),
        "results",
    )
    check(
        "a CloudWatch ALARM is an alert keyed by its ARN, with an incident",
        len(alerts) == 1
        and alerts[0]["incident_id"] is not None
        and field(alerts[0], "summary", str)
        == "checkout-5xx: Threshold Crossed: 7% > 5%",
        repr(alerts),
    )
    incident_id = field(alerts[0], "incident_id", int)
    deliver(notification("n-2", _alarm("OK", "Threshold back under"), "OK")).expect(202)
    after = objs(
        lead.get(f"/api/alerts?dedup_key=cloudwatch.{ALARM_ARN}", IN_ACME).expect(200),
        "results",
    )
    state = field(
        obj(lead.get(f"/api/incidents/{incident_id}", IN_ACME).expect(200)),
        "state",
        str,
    )
    check(
        "its OK resolves the alert and the incident",
        field(after[0], "state", str) == "resolved" and state == "resolved",
        repr((after, state)),
    )

    tampered = deliver(
        notification("n-3", _alarm("ALARM", "x"), "ALARM"),
        tamper=_alarm("ALARM", "forged"),
    )
    untrusted = deliver(
        notification("n-4", _alarm("ALARM", "x"), "ALARM"),
        cert_url="https://elsewhere.example/SimpleNotificationService-x.pem",
    )
    check(
        "a signature that does not verify, a certificate at an untrusted host: 403",
        is_unified(tampered, 403) and is_unified(untrusted, 403),
        f"{tampered.status} {untrusted.status}",
    )

    deliver(notification("n-5", "the nightly backup failed", "Backup failed")).expect(
        202
    )
    plain = objs(
        lead.get("/api/alerts?dedup_key=sns.n-5", IN_ACME).expect(200), "results"
    )
    check(
        "a plain-text notification is one alert, named by its Subject",
        len(plain) == 1 and field(plain[0], "summary", str) == "Backup failed",
        repr(plain),
    )
    no_key = Session(base).post(
        "/v2/sns",
        json.dumps(signer.signed(notification("n-6", "x", "y"), cert_url=cert)),
        content_type="text/plain",
    )
    check("a delivery with no key is 401", is_unified(no_key, 401), no_key.body[:200])


def main() -> bool:
    print("=" * 64)
    print("hyperpager — Amazon SNS and CloudWatch alarms")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    receiver = Receiver(RECEIVER_PORT)
    server_env = {
        **env,
        # The test signer stands in for SNS, on loopback.
        "HYPER_SNS_ALLOW_HTTP": "1",
        "HYPER_SNS_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
        "HYPER_SNS_TRUSTED_HOSTS": f"127.0.0.1:{RECEIVER_PORT}",
    }
    signer = SnsSigner.generate()
    receiver.start()
    try:
        with AppRunner(
            APP, port=PORT, readiness_path="/health", env=server_env
        ) as runner:
            tour(runner.url(), receiver, signer)
    finally:
        receiver.stop()
    return finish()


if __name__ == "__main__":
    run_main(main)
