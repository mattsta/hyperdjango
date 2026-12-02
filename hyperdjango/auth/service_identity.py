"""Service identities: the credential a machine caller holds, end to end.

A service that other services call — a secret store, a change-notification
hub — identifies each caller by a named identity row: a signed bearer token
(or a mutual-TLS client certificate whose CN is the name), coarse scopes on
the identity, and the service's own grants on top. Two bundled services each
built that whole chain by hand: the identity model and its signing keys, the
name and scope grammar, token-or-certificate resolution with fingerprint
pinning, a TTL cache of the caller's grants, a gate that audits its own
denials, a batched access log with a per-row idempotency key, the mint /
reactivate / revoke endpoints, the audit query and the gated ``/metrics``
scrape. The copies had already drifted — one checked the identity-name
grammar and the other accepted any 3..128 characters; one audited an admin
denial as ``denied`` and the other as ``invalid``/``conflict``/``not_found``;
neither could rotate a leaked token without retiring the identity's name.

This module is that chain once. What stays in a service is only what is its
own: which resources its grants name and how a grant covers a request (a
subject prefix, a namespace), and the extra columns its access rows carry.

* :class:`ServiceIdentityMixin` — the identity row. Its token signing keys are
  the deployment's API-key secrets bound to the model's table
  (:func:`~hyperdjango.signing.api_key_signing_keys`); a model that names its
  own ``TokenConfig.keys`` is refused at class creation, so an identity token
  can never be signed with a key from source. ``mint`` checks the name and
  scope grammar; ``rotate`` issues a new token while the previous one keeps
  working until an overlap deadline, so a fleet can roll a credential without
  an outage; ``revoke`` and ``reactivate`` flip the one switch both
  authentication legs check.
* :class:`ServiceAccessLogMixin` + :class:`ServiceAccessLog` — the access
  trail: one row per gated action, denials included, buffered by
  :class:`~hyperdjango.batchwriter.BatchWriter` and inserted under the row's
  idempotency key so a flush retried after a lost COMMIT reply writes nothing
  twice. Every row also counts in ``hyperdjango_service_access_total{action,
  outcome}``.
* :class:`ServiceIdentityAuth` — the authority. ``authenticate`` resolves a
  request or WebSocket (bearer token, then certificate) to a
  :class:`ServicePrincipal` (``via=PrincipalVia.SERVICE``) carrying the
  caller's grant snapshot, cached per identity for ``cache_ttl_seconds`` seconds;
  ``gate`` adds the scope and grant checks and audits its own denial.
  ``mount_identity_admin`` and ``mount_access_log_query`` register the
  endpoints both services exposed (``/metrics`` is the platform's one,
  ``app.mount_metrics``, gated by the scrape token like every service's).

Usage::

    class Identity(ServiceIdentityMixin, TimestampMixin):
        class Meta:
            table = "svc_identities"

        class TokenConfig:
            key_display_prefix = "svc_"

        id: int = Field(primary_key=True, auto=True)

    class AccessLog(ServiceAccessLogMixin, TimestampMixin):
        class Meta:
            table = "svc_access_log"

        id: int = Field(primary_key=True, auto=True)
        subject: str = Field(default="", index=True)

    access = ServiceAccessLog(AccessLog, flush_interval_seconds=1.0, flush_batch=200)
    access.install(app)
    auth = ServiceIdentityAuth(
        Identity, grants=load_grants, access_log=access, cache_ttl_seconds=15.0
    )
    auth.mount_identity_admin(
        app, prefix="/v1/admin/identities", scope="admin",
        default_scopes="read", target_field="subject",
    )

    @app.get("/v1/things/{name}")
    async def thing(request, name: str):
        caller = await auth.gate(request, action="read", scope="read", subject=name)
        ...
"""

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar, Self

from hyperdjango._hyperdjango_native import _time_utc_datetime as _utc_now
from hyperdjango.auth.seed_utils import SeedCredential, hand_out_credentials
from hyperdjango.auth.user import PrincipalVia
from hyperdjango.batchwriter import BatchWriter
from hyperdjango.db import is_unique_violation
from hyperdjango.exceptions import HTTPException
from hyperdjango.expressions import F, Q
from hyperdjango.identity import has_scope, parse_scopes, resolve_identity
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.ledger import LedgerEntry, insert_new_rows
from hyperdjango.logging import logger
from hyperdjango.models import Field, Index, Model
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.signing import APIKeyResult, SignedAPIKeyMixin, api_key_signing_keys
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.ttlcache import TTLCache
from hyperdjango.types import JSONValue
from hyperdjango.websocket import WebSocket, ZigWebSocket

__all__ = [
    "IDENTITY_NAME_RE",
    "SCOPE_RE",
    "RotatedKey",
    "ServiceAccessLog",
    "ServiceAccessLogMixin",
    "ServiceIdentityAuth",
    "ServiceIdentityMixin",
    "ServicePrincipal",
    "valid_identity_name",
    "valid_scopes",
]

#: What a caller authenticates on: an HTTP request or a WebSocket upgrade.
type ServiceSource = Request | ZigWebSocket | WebSocket

#: A service identity's name: 3..128 characters of lowercase letters, digits
#: and ``:_.-``, starting and ending alphanumeric. The name is matched against
#: a client certificate's CN and written into every access row and the admin
#: UI, so control characters, whitespace and non-ASCII are refused outright.
IDENTITY_NAME_RE = immortal(re.compile(r"^[a-z0-9][a-z0-9:_.-]{1,126}[a-z0-9]\Z"))

#: One scope name: a lowercase identifier of at most 32 characters. ``*`` is
#: the wildcard every scope check accepts (:func:`hyperdjango.identity.has_scope`).
SCOPE_RE = immortal(re.compile(r"^[a-z][a-z_]{0,31}\Z"))

#: The longest identity name: the grammar's own ceiling, checked before the
#: pattern runs so an oversized name costs one length read.
MAX_IDENTITY_NAME_LEN = 128
#: The longest scope list an identity may carry (the ``scopes`` column is a
#: comma-separated string an admin supplies); checked before it is split.
MAX_SCOPES_LEN = 512

#: The longest overlap a rotation may leave the previous token working for.
MAX_ROTATION_OVERLAP = timedelta(days=30)

# Access-log query limits: a page is at most this many rows.
_AUDIT_DEFAULT_LIMIT = 100
_AUDIT_MAX_LIMIT = 500
# Digits beyond this many are not parsed: the value is past every cap anyway,
# and int() of an enormous digit string is work an anonymous caller chooses.
_AUDIT_LIMIT_MAX_DIGITS = 6

_grant_cache_lookups = CounterVec(
    "hyperdjango_service_identity_grant_cache_total",
    "Service-identity grant-snapshot lookups by result (hit/miss).",
    ("result",),
)
_service_access = CounterVec(
    "hyperdjango_service_access_total",
    "Service-identity access-log rows by action and outcome.",
    ("action", "outcome"),
)


def valid_identity_name(name: str) -> bool:
    """Whether ``name`` is a service identity name (``IDENTITY_NAME_RE``)."""
    if len(name) > MAX_IDENTITY_NAME_LEN:
        return False
    return bool(IDENTITY_NAME_RE.match(name))


def valid_scopes(scopes: str) -> bool:
    """Whether ``scopes`` is a comma-separated list of scope names.

    Whitespace around an entry and empty entries are ignored, as
    :func:`~hyperdjango.identity.parse_scopes` ignores them; every remaining
    entry is a ``SCOPE_RE`` name or the ``*`` wildcard, and there is at least
    one, and the list is at most ``MAX_SCOPES_LEN`` characters. Anything else
    fails closed.
    """
    if len(scopes) > MAX_SCOPES_LEN:
        return False
    tokens = [token.strip() for token in scopes.split(",") if token.strip()]
    # bounded: MAX_SCOPES_LEN — at most 257 entries in a 512-character list
    return bool(tokens) and all(
        token == "*" or SCOPE_RE.match(token) for token in tokens
    )


# ── The identity row ───────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class RotatedKey:
    """A rotation's result.

    Attributes:
        identity_id: The identity whose token was rotated.
        raw_key: The new token. Shown once.
        previous_valid_until: When the previous token stops authenticating;
            None when the rotation left it no overlap (it stopped at once).
    """

    identity_id: int
    raw_key: str
    previous_valid_until: datetime | None

    def __init__(
        self, identity_id: int, raw_key: str, previous_valid_until: datetime | None
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "identity_id", identity_id)
        object_setattr(self, "raw_key", raw_key)
        object_setattr(self, "previous_valid_until", previous_valid_until)


class ServiceIdentityMixin(SignedAPIKeyMixin):
    """A service or operator identity: one name, one live token, scopes.

    A concrete model declares ``Meta.table`` and a ``TokenConfig`` naming only
    its ``key_display_prefix``; the signing keys are derived here from the
    deployment's API-key secrets for that table. Declaring ``keys`` is refused.

    ``previous_key_hash`` / ``previous_key_expires_at`` hold the token a
    rotation replaced, which keeps authenticating until the deadline. One
    rotation slot: rotating again inside an overlap ends the older token.
    """

    class Meta:
        abstract = True

    name: str = Field(unique=True)
    # Optional certificate pinning: a comma-separated allow-list of SHA-256
    # fingerprints. Empty accepts any CA-issued certificate with this CN;
    # removing one fingerprint revokes that one leaked certificate.
    cert_fingerprint: str = Field(default="")
    # The token the last rotation replaced, and when it stops working. Unique
    # like key_hash: it is the btree the overlap leg of a verify probes.
    previous_key_hash: str | None = Field(default=None, unique=True, exclude=True)
    previous_key_expires_at: datetime | None = Field(default=None)

    def __init_subclass__(cls, **kwargs) -> None:
        config = cls.__dict__.get("TokenConfig")
        if config is not None:
            if "keys" in config.__dict__:
                raise TypeError(
                    f"{cls.__name__}.TokenConfig.keys: a service identity's "
                    "signing keys are the deployment's API-key secrets for its "
                    "table; declare only key_display_prefix"
                )
            meta = cls.__dict__.get("Meta")
            table = meta.__dict__.get("table") if meta is not None else None
            if not table:
                raise TypeError(
                    f"{cls.__name__}: a service identity declares Meta.table, "
                    "which its token signing keys are bound to"
                )
            config.keys = api_key_signing_keys(table)
        super().__init_subclass__(**kwargs)

    @classmethod
    async def verify_reference_hash(cls, reference_hash: str, db=None):
        """The active identity whose current token, or whose previous token
        still inside its rotation overlap, is ``reference_hash``; else None."""
        now = _utc_now()
        qs = cls.objects if db is None else cls.objects.using(db)
        instance = await qs.filter(
            Q(key_hash=reference_hash)
            | Q(previous_key_hash=reference_hash, previous_key_expires_at__gt=now),
            is_active=True,
        ).first()
        if instance is None:
            return None
        if instance.expires_at is not None and now > instance.expires_at:
            return None
        return instance

    @classmethod
    async def mint(cls, name: str, scopes: str, db=None) -> APIKeyResult:
        """Create the identity ``name`` with ``scopes`` and its first token.

        Raises ValueError for a name or scope list outside the grammar, and
        the database's unique violation when the name is taken.
        """
        if not valid_identity_name(name):
            raise ValueError(f"invalid service identity name {name!r}")
        if not valid_scopes(scopes):
            raise ValueError(f"invalid scopes {scopes!r}")
        return await cls.generate(db=db, name=name, scopes=scopes)

    @classmethod
    async def rotate(
        cls, name: str, *, overlap: timedelta, db=None
    ) -> RotatedKey | None:
        """Give the active identity ``name`` a new token.

        The previous token keeps authenticating for ``overlap`` (zero ends it
        at once); a token an earlier rotation left in its overlap ends now.
        One UPDATE: PostgreSQL evaluates every SET against the row as it was,
        so ``previous_key_hash`` receives the token being replaced. Returns
        None when no active identity has that name.
        """
        if overlap < timedelta(0) or overlap > MAX_ROTATION_OVERLAP:
            raise ValueError(
                f"rotation overlap {overlap!r} is outside 0..{MAX_ROTATION_OVERLAP!r}"
            )
        material = cls.new_key_material()
        until = _utc_now() + overlap if overlap > timedelta(0) else None
        qs = cls.objects if db is None else cls.objects.using(db)
        rows = await qs.filter(name=name, is_active=True).update(
            previous_key_hash=F("key_hash") if until is not None else None,
            previous_key_expires_at=until,
            key_hash=material.reference_hash,
            key_prefix=material.key_prefix,
            returning=["id"],
        )
        if not rows:
            return None
        return RotatedKey(
            identity_id=rows[0]["id"],
            raw_key=material.raw_key,
            previous_valid_until=until,
        )

    @classmethod
    async def revoke(cls, name: str, db=None) -> int | None:
        """Deactivate ``name``: its tokens and certificate stop authenticating.

        Returns the identity's id, or None when no identity has that name.
        Revoking a revoked identity is a no-op that still returns its id.
        """
        qs = cls.objects if db is None else cls.objects.using(db)
        rows = await qs.filter(name=name).update(is_active=False, returning=["id"])
        return rows[0]["id"] if rows else None

    @classmethod
    async def reactivate(cls, name: str, db=None) -> int | None:
        """Re-enable the REVOKED identity ``name`` with its existing token.

        Returns its id, or None when no revoked identity has that name (it is
        unknown, or already active). Rotate afterwards when the revocation was
        for a compromise: reactivation revives the old credential.
        """
        qs = cls.objects if db is None else cls.objects.using(db)
        rows = await qs.filter(name=name, is_active=False).update(
            is_active=True, returning=["id"]
        )
        return rows[0]["id"] if rows else None

    @classmethod
    async def current_token_of(cls, name: str, raw_key: str, db=None) -> bool:
        """Whether ``raw_key`` is the active identity ``name``'s CURRENT token.

        A token still inside a rotation overlap authenticates, but stops by
        itself: it is not current, so a seed does not hand it out.
        """
        identity = await cls.verify(raw_key, db=db)
        return (
            identity is not None
            and identity.name == name
            and identity.key_hash == cls.reference_hash(raw_key)
        )

    @classmethod
    async def seed_identities(
        cls, identities: Mapping[str, str], tokens_path: Path, db=None
    ) -> dict[str, Self]:
        """Ensure each ``name -> scopes`` identity exists and ``tokens_path``
        holds a verified token for it (:func:`hand_out_credentials`).

        A missing identity is minted; an existing one whose token on file does
        not verify as its current token has its key rotated (no overlap: the
        file's token was already dead). A revoked identity is left revoked and
        withheld from the file. Returns every declared identity row by name.
        """
        qs = cls.objects if db is None else cls.objects.using(db)

        def credential(name: str, scopes: str) -> SeedCredential:
            async def verifies(raw_key: str) -> bool:
                return await cls.current_token_of(name, raw_key, db=db)

            async def issue() -> str | None:
                if not await qs.filter(name=name).exists():
                    return (await cls.mint(name, scopes, db=db)).raw_key
                rotated = await cls.rotate(name, overlap=timedelta(0), db=db)
                return rotated.raw_key if rotated is not None else None

            return SeedCredential(name=name, verifies=verifies, issue=issue)

        await hand_out_credentials(
            tokens_path,
            [credential(name, scopes) for name, scopes in identities.items()],
        )
        rows = await qs.filter(name__in=list(identities)).all()
        return {row.name: row for row in rows}


# ── The access trail ───────────────────────────────────────────────────────


class ServiceAccessLogMixin(Model):
    """One row per gated action of a service, denials included.

    A concrete model adds its primary key and whatever columns name the
    resource an action touched (a subject, a namespace and key).
    """

    class Meta:
        abstract = True
        # created_at comes from TimestampMixin; indexed so a retention window
        # bounds the log without scanning it.
        indexes = [Index(fields=("created_at",))]

    identity: str = Field(default="", index=True)  # "" = unauthenticated
    action: str = Field(index=True)
    outcome: str = Field(index=True)
    client_ip: str = Field(default="")
    auth_method: str = Field(default="")  # token / cert / "" (none)
    fingerprint: str = Field(default="")  # client-certificate SHA-256
    # The batch writer's key for this row, unique so that a flush retried
    # after a lost COMMIT reply inserts nothing the first attempt wrote.
    idempotency_key: str | None = Field(default=None, unique=True)


@dataclass(init=False)
class ServiceAccessLog[L: ServiceAccessLogMixin]:
    """The batched writer of a service's access rows.

    ``observe(row, principal)``, when given, is called with every row as it
    is recorded (on the recording coroutine, before it is buffered) — for a
    service metric whose labels come from the row, bounded by the caller's
    grants. ``install(app)`` registers the periodic flush and shutdown drain.
    """

    model: type[L]
    _writer: BatchWriter[L]
    _observe: Callable[[L, ServicePrincipal | None], None] | None

    def __init__(
        self,
        model: type[L],
        *,
        flush_interval_seconds: float,
        flush_batch: int,
        observe: Callable[[L, ServicePrincipal | None], None] | None = None,
    ) -> None:
        self.model = model
        self._observe = observe
        self._writer = BatchWriter(
            self._persist,
            flush_batch=flush_batch,
            flush_interval_seconds=flush_interval_seconds,
            name=f"{model._meta.table}_writer",
        )

    async def _persist(self, entries: list[LedgerEntry[L]]) -> None:
        rows: list[L] = []
        for entry in entries:
            entry.row.idempotency_key = entry.key
            rows.append(entry.row)
        await insert_new_rows(self.model, rows, conflict=("idempotency_key",))

    async def record(
        self,
        source: ServiceSource | None,
        *,
        action: str,
        outcome: str,
        principal: ServicePrincipal | None = None,
        identity: str = "",
        auth_method: str = "",
        fingerprint: str = "",
        **columns: str | int,
    ) -> None:
        """Buffer one access row.

        ``principal`` names the caller and how it authenticated; without one
        the row carries ``identity``/``auth_method``/``fingerprint`` as given
        (an unauthenticated or half-authenticated denial). ``columns`` are
        the concrete model's own fields. The client IP is read from an HTTP
        request; a WebSocket row has none.
        """
        if principal is not None:
            identity = principal.name
            auth_method = principal.method
            fingerprint = principal.fingerprint
        row = self.model(
            identity=identity,
            action=action,
            outcome=outcome,
            client_ip=(source.client_ip or "") if isinstance(source, Request) else "",
            auth_method=auth_method,
            fingerprint=fingerprint,
            # Stamped here, not left to the model default: the batch insert
            # writes exactly the fields present on the instance.
            created_at=_utc_now(),
            **columns,
        )
        _service_access.inc_tuple((action, outcome))
        if self._observe is not None:
            self._observe(row, principal)
        await self._writer.record(row)

    async def flush_pending(self) -> None:
        """Write everything buffered — before a read of the trail."""
        await self._writer.flush_pending()

    def install(self, app) -> None:
        """Register the periodic flush and shutdown drain on ``app``."""
        self._writer.install(app)


pin_class(ServiceAccessLog)


# ── The principal and the authority ────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class ServicePrincipal[G]:
    """A service caller, authenticated.

    Attributes:
        identity_id: The identity row's id.
        name: The identity's name.
        scopes: Its parsed scopes (``*`` grants every one).
        grants: The service's grant snapshot for it (cached per identity).
        method: ``"token"`` or ``"cert"``.
        fingerprint: The client certificate's SHA-256 (cert method), else "".
    """

    #: A credential no person holds.
    via: ClassVar[PrincipalVia] = PrincipalVia.SERVICE

    identity_id: int
    name: str
    scopes: frozenset[str]
    grants: G
    method: str
    fingerprint: str

    def __init__(
        self,
        identity_id: int,
        name: str,
        scopes: frozenset[str],
        grants: G,
        method: str,
        fingerprint: str,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "identity_id", identity_id)
        object_setattr(self, "name", name)
        object_setattr(self, "scopes", scopes)
        object_setattr(self, "grants", grants)
        object_setattr(self, "method", method)
        object_setattr(self, "fingerprint", fingerprint)

    @property
    def is_authenticated(self) -> bool:
        return True

    def has_scope(self, scope: str) -> bool:
        """Whether the identity holds ``scope`` (or ``*``)."""
        return has_scope(self.scopes, scope)

    def require_scope(self, scope: str) -> None:
        """403 unless the identity holds ``scope``."""
        if not has_scope(self.scopes, scope):
            raise HTTPException(403, f"Scope {scope!r} required")


pin_class(ServicePrincipal)


@dataclass(slots=True, init=False)
class _Resolution[G]:
    """How far one gate got: for the denial row when it stops early."""

    principal: ServicePrincipal[G] | None
    method: str
    fingerprint: str

    def __init__(self) -> None:
        self.principal = None
        self.method = ""
        self.fingerprint = ""


pin_class(_Resolution)


def _audit_limit(raw: str) -> int:
    """A page size from a query parameter: ASCII digits, capped; else default."""
    if not raw or not (raw.isascii() and raw.isdigit()):
        return _AUDIT_DEFAULT_LIMIT
    if len(raw) > _AUDIT_LIMIT_MAX_DIGITS:
        return _AUDIT_MAX_LIMIT
    value = int(raw)
    if value == 0:
        return _AUDIT_DEFAULT_LIMIT
    return min(value, _AUDIT_MAX_LIMIT)


async def _json_object(request: Request) -> dict[str, JSONValue]:
    """The body as a JSON object, or a 400."""
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Request body must be a JSON object")
    return body


@dataclass(init=False)
class ServiceIdentityAuth[I: ServiceIdentityMixin, G]:
    """Authenticate service callers of one identity model; audit every gate.

    ``grants(identity_id)`` loads the service's grant snapshot for an
    identity; the snapshot is cached for ``cache_ttl_seconds`` seconds and dropped by
    :meth:`invalidate` (every endpoint here that changes an identity calls it,
    and a service calls it after changing a grant).
    """

    model: type[I]
    access_log: ServiceAccessLog
    _grants: Callable[[int], Awaitable[G]]
    _cache: TTLCache[int, G]

    def __init__(
        self,
        model: type[I],
        *,
        grants: Callable[[int], Awaitable[G]],
        access_log: ServiceAccessLog,
        cache_ttl_seconds: float,
    ) -> None:
        self.model = model
        self.access_log = access_log
        self._grants = grants
        self._cache = TTLCache(
            cache_ttl_seconds,
            counter=_grant_cache_lookups,
            hit_values=("hit",),
            miss_values=("miss",),
        )

    def invalidate(self, identity_id: int | None = None) -> None:
        """Drop the cached grants of ``identity_id`` (all when None)."""
        self._cache.invalidate(identity_id)

    async def _resolve(
        self, source: ServiceSource, into: _Resolution[G]
    ) -> ServicePrincipal[G]:
        resolved = await resolve_identity(
            source, self.model, fingerprint_field="cert_fingerprint"
        )
        into.method = resolved.method
        into.fingerprint = resolved.fingerprint
        identity = resolved.identity
        grants = await self._cache.get(identity.id, lambda: self._grants(identity.id))
        principal = ServicePrincipal(
            identity_id=identity.id,
            name=identity.name,
            scopes=parse_scopes(identity.scopes),
            grants=grants,
            method=resolved.method,
            fingerprint=resolved.fingerprint,
        )
        into.principal = principal
        return principal

    async def authenticate(self, source: ServiceSource) -> ServicePrincipal[G]:
        """The caller of ``source`` (bearer token, then client certificate).

        Raises HTTPException 401/403 on any failure — fail closed. Writes no
        access row; :meth:`gate` is the audited form.
        """
        return await self._resolve(source, _Resolution())

    async def gate(
        self,
        source: ServiceSource,
        *,
        action: str,
        scope: str | None = None,
        check: Callable[[ServicePrincipal[G]], None] | None = None,
        **columns: str | int,
    ) -> ServicePrincipal[G]:
        """Authenticate, require ``scope``, run ``check``; audit a denial.

        A denial (any HTTPException on the way) writes one ``denied`` row
        carrying as much of the caller as was established, plus ``columns``,
        and re-raises. Passing writes nothing: passing the gate is not the
        action's outcome, and the handler records the one row that is.
        """
        state: _Resolution[G] = _Resolution()
        try:
            principal = await self._resolve(source, state)
            if scope is not None:
                principal.require_scope(scope)
            if check is not None:
                check(principal)
        except HTTPException:
            await self.access_log.record(
                source,
                action=action,
                outcome="denied",
                principal=state.principal,
                auth_method=state.method,
                fingerprint=state.fingerprint,
                **columns,
            )
            raise
        return principal

    # ── Endpoints ─────────────────────────────────────────────────────────

    def mount_identity_admin(
        self,
        app,
        *,
        prefix: str,
        scope: str,
        default_scopes: str,
        target_field: str,
        default_overlap: timedelta = timedelta(hours=1),
    ) -> None:
        """Register the identity provisioning endpoints under ``prefix``.

        * ``POST {prefix}`` ``{"name", "scopes"?, "reactivate"?}`` — mint an
          identity (201 with its token, shown once) or, with
          ``reactivate: true`` on a revoked name, re-enable it (200). A taken
          name is 409; action ``admin_identity``.
        * ``DELETE {prefix}/{name}`` — revoke (200, 404); ``admin_revoke``.
        * ``POST {prefix}/{name}/rotate`` ``{"overlap_seconds"?}`` — a new
          token; the previous one works until ``previous_valid_until``
          (``default_overlap`` when not given, at most 30 days);
          ``admin_rotate``.

        Every call needs ``scope`` and writes one access row whose
        ``target_field`` column names the identity: outcome ``ok``,
        ``invalid`` (400), ``conflict`` (409), ``not_found`` (404) or
        ``denied`` (the gate).
        """
        auth = self
        model = self.model
        log = self.access_log

        async def _row(request, caller, action: str, outcome: str, target: str):
            await log.record(
                request,
                action=action,
                outcome=outcome,
                principal=caller,
                **{target_field: target},
            )

        async def create_identity(request):
            caller = await auth.gate(request, action="admin_identity", scope=scope)
            name = ""
            try:
                body = await _json_object(request)
                raw_name = body.get("name", "")
                name = raw_name if isinstance(raw_name, str) else ""
                if not isinstance(raw_name, str) or not valid_identity_name(raw_name):
                    raise HTTPException(400, "Invalid identity name")
                scopes = body.get("scopes", "") or default_scopes
                if not isinstance(scopes, str) or not valid_scopes(scopes):
                    raise HTTPException(400, "Invalid scopes")
                reactivate = body.get("reactivate", False) is True
            except HTTPException:
                await _row(request, caller, "admin_identity", "invalid", name)
                raise
            if reactivate:
                revived = await model.reactivate(name)
                if revived is not None:
                    auth.invalidate(revived)
                    logger.info(
                        "Identity {n} reactivated by {a}", n=name, a=caller.name
                    )
                    await _row(request, caller, "admin_identity", "ok", name)
                    return Response.json({"name": name, "reactivated": True})
            try:
                result = await model.mint(name, scopes)
            except Exception as exc:  # noqa: BLE001 - re-raised unless the name is taken
                if not is_unique_violation(exc):
                    raise
                await _row(request, caller, "admin_identity", "conflict", name)
                raise HTTPException(409, "Identity already exists") from None
            logger.info("Identity {n} minted by {a}", n=name, a=caller.name)
            await _row(request, caller, "admin_identity", "ok", name)
            return Response.json(
                {"name": name, "scopes": scopes, "token": result.raw_key}, status=201
            )

        async def revoke_identity(request, name: str):
            caller = await auth.gate(
                request, action="admin_revoke", scope=scope, **{target_field: name}
            )
            identity_id = await model.revoke(name)
            if identity_id is None:
                await _row(request, caller, "admin_revoke", "not_found", name)
                raise HTTPException(404, "Identity not found")
            auth.invalidate(identity_id)
            await _row(request, caller, "admin_revoke", "ok", name)
            return Response.json({"revoked": name})

        async def rotate_identity(request, name: str):
            caller = await auth.gate(
                request, action="admin_rotate", scope=scope, **{target_field: name}
            )
            overlap = default_overlap
            try:
                body = await _json_object(request) if request.body else {}
                seconds = body.get("overlap_seconds")
                if seconds is not None:
                    if (
                        not isinstance(seconds, int)
                        or isinstance(seconds, bool)
                        or seconds < 0
                        or seconds > MAX_ROTATION_OVERLAP.total_seconds()
                    ):
                        raise HTTPException(
                            400,
                            "overlap_seconds must be an integer in "
                            f"0..{int(MAX_ROTATION_OVERLAP.total_seconds())}",
                        )
                    overlap = timedelta(seconds=seconds)
            except HTTPException:
                await _row(request, caller, "admin_rotate", "invalid", name)
                raise
            rotated = await model.rotate(name, overlap=overlap)
            if rotated is None:
                await _row(request, caller, "admin_rotate", "not_found", name)
                raise HTTPException(404, "Active identity not found")
            auth.invalidate(rotated.identity_id)
            logger.info("Identity {n} rotated by {a}", n=name, a=caller.name)
            await _row(request, caller, "admin_rotate", "ok", name)
            until = rotated.previous_valid_until
            return Response.json(
                {
                    "name": name,
                    "token": rotated.raw_key,
                    "previous_valid_until": until.isoformat() if until else None,
                }
            )

        app.post(prefix)(create_identity)
        app.delete(prefix + "/{name}")(revoke_identity)
        app.post(prefix + "/{name}/rotate")(rotate_identity)

    def mount_access_log_query(
        self,
        app,
        *,
        path: str,
        scope: str,
        filters: tuple[str, ...],
        columns: tuple[str, ...],
    ) -> None:
        """Register ``GET {path}``: the newest access rows (``scope`` required).

        Each query parameter named in ``filters`` narrows by equality on that
        column; ``limit`` is a page size (default 100, at most 500). The
        buffered rows are written first, so an auditor reads its own era.
        Each entry carries ``at``, the common columns and ``columns``.
        """
        auth = self
        log = self.access_log
        shown = frozenset(
            ("identity", "action", "outcome", "client_ip", "auth_method", "fingerprint")
            + columns
        )

        async def query_access_log(request):
            caller = await auth.gate(request, action="audit_query", scope=scope)
            await log.flush_pending()
            qs = log.model.objects
            for name in filters:
                value = request.query(name)
                if value:
                    qs = qs.filter(**{name: value})
            limit = _audit_limit(request.query("limit", ""))
            # bounded: _AUDIT_MAX_LIMIT — _audit_limit caps the page at 500 rows
            # and parses at most _AUDIT_LIMIT_MAX_DIGITS digits
            rows = await qs.order_by("-id").limit(limit).all()
            await log.record(
                request, action="audit_query", outcome="ok", principal=caller
            )
            entries: list[dict[str, JSONValue]] = []
            for row in rows:
                entry = row.to_dict(include=shown)
                entry["at"] = row.created_at.isoformat()
                entries.append(entry)
            return Response.json({"entries": entries})

        app.get(path)(query_access_log)


pin_class(ServiceIdentityAuth)


# Built or type-tested on every service call: the principal per call, the
# record of how far a gate got, and the authority and writer whose methods
# every call reaches.
pin_class(ServicePrincipal)
pin_class(_Resolution)
pin_class(ServiceIdentityAuth)
pin_class(ServiceAccessLog)
pin_class(RotatedKey)
