"""Amazon SNS as a source: verified messages, confirmed subscriptions.

An SNS topic delivers to an HTTPS endpoint three kinds of message — a
``SubscriptionConfirmation`` when the subscription is made, then each
``Notification``, and an ``UnsubscribeConfirmation`` — every one signed by
SNS. This module is what an endpoint needs to trust one:

* :meth:`SnsMessage.from_json` reads a message (SNS posts it as
  ``text/plain``) and refuses one missing what its type needs, by name;
* :func:`canonical` is the text SNS signed, per its documented format (each
  signed field's name and value on lines of their own, in the order AWS
  fixes for the message's type);
* :func:`verify` checks the signature — RSA PKCS #1 v1.5 with SHA-1
  (``SignatureVersion`` 1) or SHA-256 (2) — with the certificate at
  ``SigningCertURL``, which is trusted only on ``https`` at an SNS host
  (``sns.<region>.amazonaws.com``, ``.amazonaws.com.cn``) and a path ending
  in ``.pem``, and only inside its own validity window; certificates are
  fetched through the platform's pinned transport and held per thread;
* :func:`confirm` places the ``SubscribeURL`` visit — the GET that
  confirms a subscription — as a platform outbound call (kind
  :data:`CONFIRM_KIND`, durable, retried, recorded), its URL pinned to an
  SNS host the same way.

``SNS_TRUSTED_HOSTS`` names hosts trusted besides SNS's own and
``SNS_ALLOW_HTTP`` / ``SNS_ALLOWED_PRIVATE_NETWORKS`` open plain http and
private addresses — development only (a test serving its own certificate on
loopback); ``hyper doctor`` fails the confirm kind's opened policy with
DEBUG off.
"""

import base64
import binascii
import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from hyperdjango.audit import EntityRef
from hyperdjango.boundedmap import Eviction, ThreadBoundedMap
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.logging import logger
from hyperdjango.outbound import OutboundFailed, OutboundFailure, request
from hyperdjango.outcalls import CallKind, OutboundCall, place_call, register_call_kind
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import TargetPolicy

MESSAGE_TYPE_HEADER = "x-amz-sns-message-type"
"""The header SNS names a message's type in (the body says it too)."""

_SNS_HOST = immortal(re.compile(r"sns\.[a-z0-9-]{1,64}\.amazonaws\.com(\.cn)?\Z"))
CERT_MAX_BYTES = 16 * 1024
CERT_TIMEOUT_SECONDS = 5.0
CERTS_PER_THREAD = 64
FIELD_MAX = 256 * 1024


class SnsType(StrEnum):
    NOTIFICATION = "Notification"
    SUBSCRIPTION_CONFIRMATION = "SubscriptionConfirmation"
    UNSUBSCRIBE_CONFIRMATION = "UnsubscribeConfirmation"


_TYPES = frozenset(t.value for t in SnsType)

#: The fields SNS signs, in its order, per type (optional ones only when present).
_SIGNED: frozendict[SnsType, tuple[str, ...]] = frozendict(
    {
        SnsType.NOTIFICATION: (
            "Message",
            "MessageId",
            "Subject",
            "Timestamp",
            "TopicArn",
            "Type",
        ),
        SnsType.SUBSCRIPTION_CONFIRMATION: (
            "Message",
            "MessageId",
            "SubscribeURL",
            "Timestamp",
            "Token",
            "TopicArn",
            "Type",
        ),
        SnsType.UNSUBSCRIBE_CONFIRMATION: (
            "Message",
            "MessageId",
            "SubscribeURL",
            "Timestamp",
            "Token",
            "TopicArn",
            "Type",
        ),
    }
)
_HASHES: frozendict[str, type[hashes.HashAlgorithm]] = frozendict(
    {"1": hashes.SHA1, "2": hashes.SHA256}
)


class SnsRefused(ValueError):
    """A message that is not an SNS message as stated (400)."""


class SnsSignatureInvalid(ValueError):
    """A message whose signature does not verify, or whose certificate is not
    trusted (403)."""


class SnsCertificateUnavailable(ValueError):
    """The signing certificate could not be read for a reason that says
    nothing about the message — its host unreachable, slow, or answering 5xx
    (503). Not a forgery: SNS retries a delivery answered 5xx, and the next
    attempt finds the certificate."""


register_exception_status(SnsRefused, 400, safe_detail=True)
register_exception_status(SnsSignatureInvalid, 403, safe_detail=True)
register_exception_status(SnsCertificateUnavailable, 503, safe_detail=True)

#: The transport failures that mean "could not ask", not "the answer was
#: wrong": the certificate may be fine.
_UNAVAILABLE = frozenset(
    {
        OutboundFailure.UNRESOLVED,
        OutboundFailure.CONNECT,
        OutboundFailure.TLS,
        OutboundFailure.TIMEOUT,
    }
)


@dataclass(frozen=True, slots=True)
class SnsMessage:
    """One SNS message, its fields as SNS sent them."""

    type: SnsType
    fields: frozendict[str, str]
    """Every string field of the message (the signed ones among them)."""

    @property
    def message_id(self) -> str:
        return self.fields["MessageId"]

    @property
    def topic_arn(self) -> str:
        return self.fields["TopicArn"]

    @property
    def message(self) -> str:
        return self.fields["Message"]

    @property
    def subject(self) -> str | None:
        return self.fields.get("Subject")

    @classmethod
    def from_json(cls, document: JSONValue) -> SnsMessage:
        """The message ``document`` states, or :class:`SnsRefused`."""
        if not isinstance(document, dict):
            raise SnsRefused("an SNS message is a JSON object")
        kind = document.get("Type")
        if not isinstance(kind, str) or kind not in _TYPES:
            raise SnsRefused(
                "Type is Notification, SubscriptionConfirmation or "
                "UnsubscribeConfirmation"
            )
        sns_type = SnsType(kind)
        fields: dict[str, str] = {}
        for name, value in document.items():
            if isinstance(value, str):
                if len(value) > FIELD_MAX:
                    raise SnsRefused(f"{name} is longer than {FIELD_MAX} characters")
                fields[name] = value
        required = (
            *(f for f in _SIGNED[sns_type] if f != "Subject"),
            "Signature",
            "SignatureVersion",
            "SigningCertURL",
        )
        missing = [f for f in required if f not in fields]
        if missing:
            raise SnsRefused(f"an SNS {kind} states {', '.join(missing)}")
        return cls(sns_type, frozendict(fields))


def canonical(message: SnsMessage) -> bytes:
    """The text SNS signed for ``message``."""
    lines: list[str] = []
    for name in _SIGNED[message.type]:
        value = message.fields.get(name)
        if value is None:
            continue  # Subject, when the notification has none
        lines.append(f"{name}\n{value}\n")
    return "".join(lines).encode("utf-8")


def checked_url(url: str) -> str:
    """``url`` when it is an SNS host's (or a trusted one's), over https
    unless ``SNS_ALLOW_HTTP``; else :class:`SnsSignatureInvalid`."""
    parts = urlsplit(url)
    scheme_ok = parts.scheme == "https" or (
        parts.scheme == "http" and bool(get_setting("SNS_ALLOW_HTTP"))
    )
    host = (parts.hostname or "").lower()
    netloc = parts.netloc.lower()
    trusted = {str(h).lower() for h in get_setting("SNS_TRUSTED_HOSTS")}
    if not scheme_ok or not (
        _SNS_HOST.match(host) or host in trusted or netloc in trusted
    ):
        raise SnsSignatureInvalid(
            "the certificate or subscribe URL is not at an SNS host over https"
        )
    return url


def target_policy() -> TargetPolicy:
    """The addresses SNS URLs may resolve to: public ones, and the
    development networks the settings let through."""
    # The two settings are read here by name (what the settings-reader gate
    # proves): opening SNS's targets opens no other caller's.
    return TargetPolicy(
        allow_http=bool(get_setting("SNS_ALLOW_HTTP")),
        allowed_networks=tuple(
            ipaddress.ip_network(n) for n in get_setting("SNS_ALLOWED_PRIVATE_NETWORKS")
        ),
    )


@dataclass(frozen=True, slots=True)
class _Cert:
    key: rsa.RSAPublicKey
    not_before: datetime
    not_after: datetime


#: Each thread's signing certificates by URL, least recently used evicted.
_CERTS: ThreadBoundedMap[str, _Cert] = ThreadBoundedMap(
    "hyperdjango.sns.certificates", CERTS_PER_THREAD, eviction=Eviction.LRU
)


async def _certificate(url: str) -> _Cert:
    held = _CERTS.mine()
    found = held.lookup(url)
    if found is not None:
        return found
    try:
        answer = await request(
            "GET",
            url,
            policy=target_policy(),
            max_bytes=CERT_MAX_BYTES,
            timeout_seconds=CERT_TIMEOUT_SECONDS,
        )
    except OutboundFailed as exc:
        if exc.kind in _UNAVAILABLE:
            logger.warning(
                "SNS signing certificate {host} unreachable ({kind}): the "
                "delivery is answered 503 and SNS retries it",
                host=urlsplit(url).hostname,
                kind=exc.kind.value,
            )
            raise SnsCertificateUnavailable(
                f"the signing certificate could not be read now ({exc.kind.value})"
            ) from None
        raise SnsSignatureInvalid(
            f"the signing certificate could not be read: {exc.kind.value}"
        ) from None
    if answer.status >= 500:
        logger.warning(
            "SNS signing certificate {host} answered {status}: the delivery is "
            "answered 503 and SNS retries it",
            host=urlsplit(url).hostname,
            status=answer.status,
        )
        raise SnsCertificateUnavailable(
            f"the signing certificate's host answered {answer.status}"
        )
    if answer.status != 200:
        raise SnsSignatureInvalid(f"the signing certificate answered {answer.status}")
    try:
        cert = x509.load_pem_x509_certificate(answer.body)
    except ValueError:
        raise SnsSignatureInvalid(
            "the signing certificate is not a PEM certificate"
        ) from None
    key = cert.public_key()
    if not isinstance(key, rsa.RSAPublicKey):
        raise SnsSignatureInvalid("the signing certificate's key is not RSA")
    found = _Cert(key, cert.not_valid_before_utc, cert.not_valid_after_utc)
    held[url] = found
    return found


async def verify(message: SnsMessage, *, at: datetime | None = None) -> None:
    """Return when ``message`` is signed by SNS (module docstring); else
    :class:`SnsSignatureInvalid` naming why not."""
    algorithm = _HASHES.get(message.fields["SignatureVersion"])
    if algorithm is None:
        raise SnsSignatureInvalid("SignatureVersion is 1 or 2")
    url = checked_url(message.fields["SigningCertURL"])
    if not urlsplit(url).path.endswith(".pem"):
        raise SnsSignatureInvalid("the signing certificate URL does not name a .pem")
    cert = await _certificate(url)
    now = utc_now() if at is None else at
    if not cert.not_before <= now <= cert.not_after:
        raise SnsSignatureInvalid("the signing certificate is not valid now")
    try:
        signature = base64.b64decode(message.fields["Signature"], validate=True)
    except binascii.Error, ValueError:
        raise SnsSignatureInvalid("the signature is not base64") from None
    try:
        cert.key.verify(signature, canonical(message), padding.PKCS1v15(), algorithm())
    except InvalidSignature:
        raise SnsSignatureInvalid("the signature does not verify") from None


CONFIRM_KIND = register_call_kind(
    CallKind(
        "hyperdjango.sns.confirm",
        "Confirm an SNS subscription (visit its SubscribeURL)",
        target_policy,
        response_bytes=8192,
        timeout_seconds=10.0,
    )
)


async def confirm(
    message: SnsMessage, owner: EntityRef, *, db: Database
) -> OutboundCall:
    """Place the visit that confirms ``message``'s subscription, for
    ``owner``, in the caller's transaction (once per message)."""
    if message.type is not SnsType.SUBSCRIPTION_CONFIRMATION:
        raise SnsRefused("only a SubscriptionConfirmation is confirmed")
    url = checked_url(message.fields["SubscribeURL"])
    return await place_call(
        CONFIRM_KIND.name,
        owner,
        url,
        method="GET",
        idempotency_key=f"sns.confirm.{message.message_id}"[:200],
        db=db,
    )


for _cls in (SnsMessage, _Cert):
    pin_class(_cls)
del _cls

__all__ = [
    "CONFIRM_KIND",
    "MESSAGE_TYPE_HEADER",
    "SnsCertificateUnavailable",
    "SnsMessage",
    "SnsRefused",
    "SnsSignatureInvalid",
    "SnsType",
    "canonical",
    "checked_url",
    "confirm",
    "target_policy",
    "verify",
]
