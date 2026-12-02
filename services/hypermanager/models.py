"""
HyperManager models.

Tables: ChangeEvent (the append-only ledger whose id is the feed position),
ManagerIdentity (a platform service identity: signed token or mTLS cert),
TopicGrant (prefix allow-list), RetentionFloor, AccessLog (the platform access
trail plus the subject an action named). Events are metadata-only records —
producers never place secret material in them.
"""

from hyperdjango.auth.service_identity import (
    ServiceAccessLogMixin,
    ServiceIdentityMixin,
)
from hyperdjango.fields import JSONField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model

# The subject grammar + prefix-matching authority lives in a dependency-free
# module (no signing key, no ORM) so the client can import it for delivery-side
# filtering without server-only config. Re-exported here for the existing
# ``from .models import subject_matches, valid_subject, ...`` call sites.
from .subjects import (  # noqa: F401
    KIND_RE,
    MAX_SUBJECT_LEN,
    SUBJECT_SEGMENT_RE,
    prefix_covered,
    subject_matches,
    valid_prefix,
    valid_subject,
)

SCOPE_ADMIN = "admin"


class ChangeEvent(TimestampMixin, Model):
    """One infrastructure change record. The auto id is the feed position."""

    class Meta:
        table = "hm_events"
        # Dedup is scoped PER PRODUCER: the key is unique within a producer,
        # not globally. Two producers using natural outbox keys (e.g.
        # "outbox-42") must each land their own event — a global unique key let
        # the second producer's get_or_create return the first's row, silently
        # dropping its event (and disclosing foreign-key existence via 200/201).
        unique_together = [("producer", "dedupe_key")]

    id: int = Field(primary_key=True, auto=True)
    producer: str = Field(index=True)  # identity name that published
    subject: str = Field(index=True)
    kind: str = Field()
    metadata: dict = create_field(JSONField(), default=dict)
    # Idempotency key for a logical publish, unique WITHIN a producer (see
    # Meta.unique_together). A publisher that retries a POST (transport failure,
    # drainer restart) reuses the same key; the (producer, dedupe_key) constraint
    # collapses that producer's retries to one ledger row, so a re-POST returns
    # the existing event instead of appending a duplicate — while a different
    # producer reusing the same key is unaffected. NULL = no dedup requested
    # (multiple NULLs are distinct in Postgres, so unpinned publishes never
    # collide).
    dedupe_key: str | None = Field(default=None)


class ManagerIdentity(ServiceIdentityMixin, TimestampMixin):
    """Producer/subscriber credential: bearer token or mTLS cert CN.

    A platform service identity: its token is signed with the deployment's
    API-key secrets for this table, and its name ("producer:hypersecret",
    "service:platform-api"), scopes, certificate pins and rotation overlap are
    the mixin's.
    """

    class Meta:
        table = "hm_identities"

    class TokenConfig:
        key_display_prefix = "hmk_"

    id: int = Field(primary_key=True, auto=True)


class TopicGrant(TimestampMixin, Model):
    """Allow-list row: identity → subject prefix, publish and/or subscribe."""

    class Meta:
        table = "hm_grants"
        unique_together = [("identity_id", "prefix")]

    id: int = Field(primary_key=True, auto=True)
    identity_id: int = Field(foreign_key=ManagerIdentity, index=True)
    prefix: str = Field()
    can_publish: bool = Field(default=False)
    can_subscribe: bool = Field(default=True)
    granted_by: str = Field(default="")


class RetentionFloor(TimestampMixin, Model):
    """Single-row marker (``id`` fixed at 1) persisting the highest ledger id the
    retention sweep has trimmed — the authoritative replay floor.

    Persisting the boundary in the shared ledger (rather than re-deriving it from
    ``min(surviving id)``) is what makes the floor correct across two failure
    modes: a fresh, never-trimmed ledger has NO marker row, so its floor is 0
    even when the first id was burned by a rolled-back insert (no spurious
    reset); and every replica in a ``pg_fanout`` deployment reads the SAME floor,
    so one replica's trim is visible to all without waiting for each to run its
    own sweep. The sweep advances it monotonically (``GREATEST`` on upsert);
    replicas cache it in-process and refresh on demand for a below-floor replay.
    """

    class Meta:
        table = "hm_retention_floor"

    id: int = Field(primary_key=True)  # fixed sentinel 1 — a single marker row
    floor: int = Field(default=0)


class AccessLog(ServiceAccessLogMixin, TimestampMixin):
    """Append-only audit trail: one row per gated action, including denials.

    "Who published/subscribed/administered what" for an mTLS control plane.
    The caller, action, outcome and how it authenticated are the platform
    access-log columns; ``subject`` is the subject, prefix, identity or grant
    the action named.
    """

    class Meta:
        table = "hm_access_log"

    id: int = Field(primary_key=True, auto=True)
    subject: str = Field(default="", index=True)
