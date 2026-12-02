"""
HyperSecret models.

6 tables: Namespace, Secret, SecretVersion, ServiceIdentity, NamespaceGrant,
AccessLog. The server persists only ciphertext + wrapped DEKs (envelope.py);
there is no column anywhere for plaintext or clear key material.
"""

from datetime import datetime

from hyperdjango.auth.service_identity import (
    ServiceAccessLogMixin,
    ServiceIdentityMixin,
)
from hyperdjango.fields import JSONField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model

# Coarse scopes carried on identities (comma-separated in the mixin's
# ``scopes`` field). Grants control *which* namespaces; scopes control *what*.
SCOPE_READ = "read"
SCOPE_WRITE = "write"
SCOPE_ADMIN = "admin"
SCOPE_AUDIT = "audit"


class Namespace(TimestampMixin, Model):
    """One trust boundary: ``env/service`` (e.g. ``prod/api``).

    ``kek_id`` names the master-key generation clients must hold to decrypt
    this namespace. The key material itself never exists server-side.
    """

    class Meta:
        table = "hs_namespaces"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)  # "prod/api"
    kek_id: str = Field()  # e.g. "prod-api-v1"
    description: str = Field(default="")
    owner: str = Field(default="")


class Secret(TimestampMixin, Model):
    """A named secret slot inside a namespace. Payloads live in versions."""

    class Meta:
        table = "hs_secrets"
        unique_together = [("namespace_id", "key")]

    id: int = Field(primary_key=True, auto=True)
    namespace_id: int = Field(foreign_key=Namespace, index=True)
    key: str = Field()
    current_version: int = Field(default=0)
    deleted_at: datetime | None = Field(default=None, index=True)
    metadata: dict = create_field(JSONField(), default=dict)
    # Indexed columns derived on write so the periodic sweeps query only the
    # rows they act on instead of scanning every secret. rotation_due is
    # parsed from the client's metadata; expiry_notified is server-managed
    # (set once the `expired` event has fired, re-armed on the next write).
    rotation_due: datetime | None = Field(default=None, index=True)
    expiry_notified: bool = Field(default=False)


class SecretVersion(TimestampMixin, Model):
    """Immutable envelope for one version of one secret.

    ``ciphertext`` is append-only forever; ``encrypted_dek``/``kek_id`` may
    change only through the audited rewrap path (KEK rotation). Both are
    ``exclude=True`` so no serializer or admin view ever emits them by
    accident — API responses that intentionally return the envelope build
    their payload explicitly.
    """

    class Meta:
        table = "hs_secret_versions"
        unique_together = [("secret_id", "version")]

    id: int = Field(primary_key=True, auto=True)
    secret_id: int = Field(foreign_key=Secret, index=True)
    version: int = Field()
    alg: str = Field(default="A256GCM")
    kek_id: str = Field()
    ciphertext: str = Field(exclude=True)  # base64 nonce||GCM(payload)
    encrypted_dek: str = Field(exclude=True)  # base64 nonce||GCM(DEK)
    created_by: str = Field(default="")  # identity name (provenance)
    rewrapped_at: datetime | None = Field(default=None)
    rewrapped_by: str = Field(default="")
    # One-deep undo for the only permitted mutation (rewrap): the prior wrapped
    # DEK + its kek_id, retained atomically each time the DEK is rewrapped. A
    # buggy or compromised rewrap that writes an unusable blob can be rolled back
    # to the immediately-preceding pair instead of bricking the version forever.
    prev_encrypted_dek: str = Field(default="", exclude=True)
    prev_kek_id: str = Field(default="")


class ServiceIdentity(ServiceIdentityMixin, TimestampMixin):
    """A service or operator credential ("service:prod-api", "operator:alice").

    A platform service identity: an HMAC-signed bearer token (forgeries
    rejected without a DB hit) signed with the deployment's API-key secrets
    for this table, SHA-256 hash at rest, shown once at mint time, rotatable
    with an overlap, revocable via ``is_active``, optionally pinned to client
    certificate fingerprints.
    """

    class Meta:
        table = "hs_identities"

    class TokenConfig:
        key_display_prefix = "hsk_"

    id: int = Field(primary_key=True, auto=True)


class NamespaceGrant(TimestampMixin, Model):
    """Allow-list row: identity → namespace. No wildcards, no policy language."""

    class Meta:
        table = "hs_grants"
        unique_together = [("identity_id", "namespace_id")]

    id: int = Field(primary_key=True, auto=True)
    identity_id: int = Field(foreign_key=ServiceIdentity, index=True)
    namespace_id: int = Field(foreign_key=Namespace, index=True)
    can_read: bool = Field(default=True)
    can_write: bool = Field(default=False)
    granted_by: str = Field(default="")


class AccessLog(ServiceAccessLogMixin, TimestampMixin):
    """Append-only audit trail. One row per access, including denials.

    The caller, action (read/write/delete/rewrap/batch_read/...), outcome
    (ok/denied/not_found/conflict/invalid), client IP and how the caller
    authenticated are the platform access-log columns, created_at indexed for
    the retention sweep; the secret slot an access touched is this service's.
    An identity-admin row names the identity in ``key``.
    """

    class Meta:
        table = "hs_access_log"

    id: int = Field(primary_key=True, auto=True)
    namespace: str = Field(default="", index=True)
    key: str = Field(default="", index=True)
    version: int = Field(default=0)
