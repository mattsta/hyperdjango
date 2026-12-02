# Amazon SNS

`hyperdjango.sns` is what an HTTPS endpoint needs to take an Amazon SNS topic
as a source — CloudWatch alarms, an application's own notifications — without
trusting anything it did not verify. SNS posts three kinds of message, each
signed: a `SubscriptionConfirmation` when the subscription is made, then each
`Notification`, and an `UnsubscribeConfirmation`.

HyperPager's `/v2/sns` is the working example
([reference](hyperpager/reference.md#amazon-sns-and-cloudwatch-alarms)):
subscribe an HTTPS endpoint with the integration key as the URL's Basic
password, and every message is verified, a subscription confirms itself, and a
CloudWatch alarm's state change becomes an alert.

## An endpoint

```python
from hyperdjango.audit import EntityRef
from hyperdjango.database import get_db
from hyperdjango.response import Response
from hyperdjango.sns import SnsMessage, SnsType, confirm, verify


@app.post("/hooks/sns")
async def sns_endpoint(request):
    message = SnsMessage.from_json(await request.json())  # SnsRefused: 400
    await verify(message)  # SnsSignatureInvalid: 403; SnsCertificateUnavailable: 503
    if message.type is SnsType.SUBSCRIPTION_CONFIRMATION:
        call = await confirm(message, EntityRef("sns_topic", 1), db=get_db())
        return Response.json({"status": "confirming", "call_id": call.id}, status=202)
    if message.type is SnsType.UNSUBSCRIBE_CONFIRMATION:
        return Response.json({"status": "unsubscribed"}, status=202)
    ...  # message.topic_arn, message.subject, message.message (the payload)
    return Response.json({"status": "accepted"}, status=202)
```

The route needs its own credential too (HyperPager's is the integration key):
a verified signature proves SNS sent the message, not that it came from YOUR
topic — check `message.topic_arn` against the topics you subscribed.

## What each step checks

- **`SnsMessage.from_json(document)`** reads a message (SNS posts it as
  `text/plain`; `request.json()` reads it whatever the content type) and
  refuses (`SnsRefused`, 400) one that is not a JSON object, whose `Type` is
  not one of the three, that lacks a field its type signs or `Signature`,
  `SignatureVersion`, `SigningCertURL`, or whose string field passes 256 KiB.
- **`verify(message)`** checks the signature — RSA PKCS #1 v1.5 with SHA-1
  (`SignatureVersion` 1) or SHA-256 (2) — over the canonical text SNS signed
  (`canonical(message)`: each signed field's name and value on lines of their
  own, in AWS's order for the type). The certificate is fetched from
  `SigningCertURL` only on `https` at an SNS host (`sns.<region>.amazonaws.com`
  or `.amazonaws.com.cn`), with a path ending in `.pem`, through the platform's
  pinned transport (at most 16 KiB, 5 s), and is used only inside its own
  validity window; each thread holds the certificates it fetched (64 at most).
  Anything that does not verify is `SnsSignatureInvalid` (403). A certificate
  that could not be READ — its host unreachable, slow, answering 5xx — is
  `SnsCertificateUnavailable` (503): not a forgery, and SNS retries a delivery
  answered 5xx.
- **`confirm(message, owner, db=)`** places the visit to `SubscribeURL` (the
  GET that confirms the subscription) as an [outbound call](outcalls.md) of
  kind `hyperdjango.sns.confirm` in the caller's transaction — durable,
  retried, its answer recorded, once per message (`sns.confirm.<MessageId>` is
  its idempotency key) — its URL held to an SNS host the same way. It needs
  `install_outcalls` (the call is sent by that queue's workers).

## Settings (development only)

| Setting | Default | What |
| ------- | ------- | ---- |
| `SNS_TRUSTED_HOSTS` | `[]` | hosts (`host` or `host:port`) trusted besides SNS's own — a test serving its own signing certificate |
| `SNS_ALLOW_HTTP` | `False` | the certificate and subscribe URLs may be plain http |
| `SNS_ALLOWED_PRIVATE_NETWORKS` | `[]` | CIDRs those URLs may resolve to though not public (a signer on loopback) |

With DEBUG off, `hyper doctor`'s `outcalls/target_policy` FAILs the confirm
kind's policy when either of the last two is on.

## Operating it

- A subscription that never confirms is a confirm call that died: `hyper
  outcalls dead-letters list --kind hyperdjango.sns.confirm` shows why (an
  expired `SubscribeURL` — SNS's confirmation tokens expire — is answered 4xx);
  re-subscribe the endpoint in AWS, or re-arm the call if the failure was
  ours.
- A forged or misconfigured message is a 403. HyperPager records it as a
  security event, and its doctor's `pager/ingest_rejections` names the key.
- 503s from `SnsCertificateUnavailable` mean this host cannot reach
  `sns.<region>.amazonaws.com` over https (an egress rule, DNS); SNS retries
  the delivery by its own policy.
