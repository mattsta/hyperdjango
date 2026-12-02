"""PostgreSQL storage for ``Idempotency-Key`` claims and responses.

Every process pointed at the same database shares one namespace of keys, so a
retry that lands on another process is still answered from the store. Its own
module, so an application that only uses the in-memory backend never has a
table created for it by ``hyper setup``.

The table is LOGGED, deliberately. An UNLOGGED table is emptied by crash
recovery, and an idempotency store that forgets its keys after a crash lets
every retry of a payment that already went through execute it again — the one
failure the header exists to prevent. The write cost is one row per keyed
request, which is small beside the work a keyed request does.

An expired row goes by the table's ``Meta.retention``: the platform's one
retention sweeper (``add_retention_sweep``) removes it, as do ``hyper
idempotency purge`` and :meth:`DatabaseIdempotencyBackend.purge_expired`. An
expired row is already invisible to every claim, so purging is housekeeping,
never correctness.
"""

from dataclasses import asdict, dataclass
from datetime import datetime

from hyperdjango.database import Database, get_db
from hyperdjango.idempotency import (
    KEY_MAX_LENGTH,
    KEY_PATTERN,
    BodyOmitted,
    Claim,
    ClaimOutcome,
    EntryState,
    IdempotencyScope,
    StoredResponse,
)
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import fast_json_dumps
from hyperdjango.native._crypto import token_hex
from hyperdjango.retention import Retention, expire


class IdempotencyRecord(TimestampMixin, Model):
    """One claimed key: its request fingerprint, and once finished its response.

    ``scope`` is the SHA-256 of the injective encoding of (principal, method,
    path, key) — fixed width, so the primary key never meets PostgreSQL's
    index-row limit whatever the path length. ``principal``, ``method``,
    ``path`` and ``idem_key`` are kept beside it for an operator reading the
    table. ``claim_token`` is what lets only the claim's owner complete or
    release it after a lease takeover.
    """

    class Meta:
        table = "hyper_idempotency_keys"
        indexes = [Index(fields=("expires_at",), name="idx_idempotency_expires")]
        retention = Retention.at_expiry("expires_at")

    scope: str = Field(primary_key=True, min_length=64, max_length=64)
    principal: str = Field(max_length=2048)
    method: str = Field(max_length=16)
    path: str = Field()
    idem_key: str = Field(min_length=1, max_length=KEY_MAX_LENGTH, pattern=KEY_PATTERN)
    fingerprint: str = Field(min_length=64, max_length=64)
    state: EntryState = Field(default=EntryState.IN_FLIGHT)
    claim_token: str = Field(max_length=64)
    status: int = Field(default=0)
    headers: dict[str, str] = Field(default={})
    body: bytes = Field(default=b"")
    body_omitted: BodyOmitted = Field(default=BodyOmitted.NONE)
    lease_expires_at: datetime = Field()
    expires_at: datetime = Field()


_TABLE = "hyper_idempotency_keys"

#: Takes a free key, or takes over one that expired or whose in-flight lease
#: ran out. Under concurrent claims PostgreSQL serialises the conflicting
#: inserts on the primary key: the first inserts, every later one re-evaluates
#: the ``WHERE`` against the committed row, finds a live claim, updates nothing
#: and returns no row. Exactly one claimant gets its own token back.
_CLAIM_SQL = f"""
INSERT INTO {_TABLE} (
    scope, principal, method, path, idem_key, fingerprint, state, claim_token,
    status, headers, body, body_omitted, lease_expires_at, expires_at
) VALUES (
    $1, $2, $3, $4, $5, $6, 'in_flight', $7, 0, '{{}}'::jsonb, ''::bytea, '',
    NOW() + $8 * INTERVAL '1 second', NOW() + $9 * INTERVAL '1 second'
)
ON CONFLICT (scope) DO UPDATE SET
    principal = EXCLUDED.principal,
    method = EXCLUDED.method,
    path = EXCLUDED.path,
    idem_key = EXCLUDED.idem_key,
    fingerprint = EXCLUDED.fingerprint,
    state = 'in_flight',
    claim_token = EXCLUDED.claim_token,
    status = 0,
    headers = '{{}}'::jsonb,
    body = ''::bytea,
    body_omitted = '',
    lease_expires_at = EXCLUDED.lease_expires_at,
    expires_at = EXCLUDED.expires_at,
    created_at = NOW(),
    updated_at = NOW()
WHERE {_TABLE}.expires_at <= NOW()
   OR ({_TABLE}.state = 'in_flight' AND {_TABLE}.lease_expires_at <= NOW())
RETURNING claim_token
"""

_LIVE_SQL = f"""
SELECT fingerprint, state, status, headers, body, body_omitted
FROM {_TABLE}
WHERE scope = $1
  AND expires_at > NOW()
  AND NOT (state = 'in_flight' AND lease_expires_at <= NOW())
"""

_COMPLETE_SQL = f"""
UPDATE {_TABLE} SET
    state = 'complete', status = $3, headers = $4, body = $5, body_omitted = $6,
    expires_at = NOW() + $7 * INTERVAL '1 second', updated_at = NOW()
WHERE scope = $1 AND claim_token = $2 AND state = 'in_flight'
"""

_RELEASE_SQL = (
    f"DELETE FROM {_TABLE} "
    "WHERE scope = $1 AND claim_token = $2 AND state = 'in_flight'"
)

_COUNTS_SQL = f"""
SELECT
    COUNT(*) AS total,
    COUNT(*) FILTER (WHERE expires_at <= NOW()) AS expired,
    COUNT(*) FILTER (WHERE state = 'in_flight' AND expires_at > NOW()) AS in_flight
FROM {_TABLE}
"""

#: A claim that lost the insert race reads the live row; if that row expired or
#: was released between the two statements the claim is simply tried again.
#: Three rounds covers two such interleavings, which is already a key being
#: hammered by concurrent retries while it expires.
_CLAIM_ROUNDS = 3


@dataclass(frozen=True, slots=True)
class IdempotencyCounts:
    """What the store holds: every row, the expired ones, the unfinished ones."""

    total: int
    expired: int
    in_flight: int


@dataclass(slots=True)
class DatabaseIdempotencyBackend:
    """Claims and responses in ``hyper_idempotency_keys``.

    ``db`` defaults to the platform's default database, resolved on each call
    so the backend can be constructed before the pool exists.
    """

    db: Database | None = None

    def _database(self) -> Database:
        return self.db if self.db is not None else get_db()

    async def claim(
        self, scope: IdempotencyScope, fingerprint: str, ttl: int, lease: int
    ) -> Claim:
        db = self._database()
        for _ in range(_CLAIM_ROUNDS):
            token = token_hex(16)
            won = await db.query_val(
                _CLAIM_SQL,
                scope.digest,
                scope.principal,
                scope.method,
                scope.path,
                scope.key,
                fingerprint,
                token,
                lease,
                ttl,
            )
            if won == token:
                return Claim(ClaimOutcome.CLAIMED, token=token)
            row = await db.query_one(_LIVE_SQL, scope.digest)
            if row is None:
                continue
            if row["fingerprint"] != fingerprint:
                return Claim(ClaimOutcome.MISMATCH)
            if row["state"] == EntryState.IN_FLIGHT:
                return Claim(ClaimOutcome.IN_FLIGHT)
            stored = StoredResponse(
                status=row["status"],
                headers=row["headers"],
                body=row["body"],
                body_omitted=BodyOmitted(row["body_omitted"]),
            )
            return Claim(ClaimOutcome.REPLAY, stored=stored)
        raise RuntimeError(
            f"Idempotency claim on {scope.method} {scope.path} did not settle in "
            f"{_CLAIM_ROUNDS} rounds: the key kept expiring or being released "
            "between the claim and the read."
        )

    async def complete(
        self, scope: IdempotencyScope, token: str, stored: StoredResponse, ttl: int
    ) -> bool:
        updated = await self._database().execute(
            _COMPLETE_SQL,
            scope.digest,
            token,
            stored.status,
            stored.headers,
            stored.body,
            str(stored.body_omitted),
            ttl,
        )
        return updated == 1

    async def release(self, scope: IdempotencyScope, token: str) -> bool:
        deleted = await self._database().execute(_RELEASE_SQL, scope.digest, token)
        return deleted == 1

    async def purge_expired(self) -> int:
        return await expire(IdempotencyRecord, db=self._database())

    async def counts(self) -> IdempotencyCounts:
        row = await self._database().query_one(_COUNTS_SQL)
        return IdempotencyCounts(
            total=row["total"], expired=row["expired"], in_flight=row["in_flight"]
        )


@dataclass(frozen=True, slots=True)
class IdempotencyReport:
    """What ``hyper idempotency`` found, and what ``purge`` removed."""

    total: int
    expired: int
    in_flight: int
    purged: int


def _json_text(value: dict[str, int | str | None]) -> str:
    """One JSON line for the operator report, through the platform codec."""
    encoded = fast_json_dumps(value)
    return encoded.decode("utf-8") if type(encoded) is bytes else encoded


async def run_idempotency_command(command: str, db_url: str, as_json: bool) -> int:
    """``hyper idempotency status|purge`` against the database at ``db_url``.

    ``status`` reports the row counts; ``purge`` deletes the expired rows and
    reports the counts after. Returns the process exit code.
    """
    if command not in ("status", "purge"):
        raise ValueError(f"hyper idempotency: unknown command {command!r}")
    db = Database(db_url, max_size=2)
    await db.connect()
    try:
        backend = DatabaseIdempotencyBackend(db=db)
        purged = await backend.purge_expired() if command == "purge" else 0
        counts = await backend.counts()
    finally:
        await db.disconnect()
    report = IdempotencyReport(
        total=counts.total,
        expired=counts.expired,
        in_flight=counts.in_flight,
        purged=purged,
    )
    if as_json:
        print(_json_text(asdict(report)))
    else:
        logger.info(
            "hyper_idempotency_keys: {total} row(s), {expired} expired, "
            "{in_flight} in flight; purged {purged}",
            total=report.total,
            expired=report.expired,
            in_flight=report.in_flight,
            purged=report.purged,
        )
    return 0


__all__ = [
    "DatabaseIdempotencyBackend",
    "IdempotencyCounts",
    "IdempotencyRecord",
    "IdempotencyReport",
    "run_idempotency_command",
]
