"""An SNS signer for tests: a self-signed RSA certificate standing in for
SNS's, and messages signed with it as SNS signs them.

    signer = SnsSigner.generate()
    receiver.script("/sns.pem", Answer(200, signer.pem))
    body = signer.signed(fields, cert_url=receiver.url("/sns.pem"))

The service under test must trust the receiver's host (``SNS_TRUSTED_HOSTS``,
``SNS_ALLOW_HTTP``, ``SNS_ALLOWED_PRIVATE_NETWORKS`` — development settings).
"""

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

from hyperdjango.clock import utc_now
from hyperdjango.immortal import pin_class
from hyperdjango.sns import SnsMessage, canonical


@dataclass(frozen=True, slots=True)
class SnsSigner:
    key: rsa.RSAPrivateKey
    pem: bytes
    not_after: datetime

    @classmethod
    def generate(cls, *, valid_for: timedelta = timedelta(days=1)) -> SnsSigner:
        """A fresh key and a certificate valid from a day ago for ``valid_for``."""
        now = utc_now()
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sns.test")])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(1)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + valid_for)
            .sign(key, hashes.SHA256())
        )
        return cls(key, cert.public_bytes(serialization.Encoding.PEM), now + valid_for)

    def signed(
        self, fields: dict[str, str], *, cert_url: str, version: str = "2"
    ) -> dict[str, str]:
        """``fields`` as SNS would deliver them: signed (SHA-256 for version
        2, SHA-1 for 1) with this signer's key, naming ``cert_url``."""
        doc = {**fields, "SignatureVersion": version, "SigningCertURL": cert_url}
        message = SnsMessage.from_json({**doc, "Signature": "AA=="})
        algorithm = hashes.SHA1() if version == "1" else hashes.SHA256()
        signature = self.key.sign(canonical(message), padding.PKCS1v15(), algorithm)
        return {**doc, "Signature": base64.b64encode(signature).decode("ascii")}


pin_class(SnsSigner)

__all__ = ["SnsSigner"]
