"""
HyperSecret — Minimal Self-Hosted Secret Manager.

An AWS-Secrets-Manager-shaped service you run inside your own security
boundary, with one defining property: the server stores only ciphertext and
wrapped data keys (envelope encryption, client-side decryption) — it cannot
read the secrets it serves. See ARCHITECTURE.md for the full design.

Demonstrates:
  - Envelope encryption with AAD slot-binding (envelope.py — client-side only)
  - Platform service identities (hashed at rest, rotatable with an overlap,
    revocable) — hyperdjango.auth.service_identity
  - Fail-closed allow-list authorization with TTL grant caching (authz.py)
  - Immutable versioning with provenance + optimistic concurrency (409)
  - Batched, never-dropped audit trail (the platform ServiceAccessLog)
  - Conditional fetch (304 via known_version) + batch fetch
  - KEK rotation via audited DEK rewrap
  - Telemetry counters + /metrics, health probes, HyperAdmin, OpenAPI docs

Run (setup + seed + serve on the registry's port, with its HyperManager
companion):
    uv run hyper service run hypersecret

API:
    GET    /v1/secrets/{env}/{service}/{key}           → fetch envelope (?version, ?known_version)
    POST   /v1/secrets/{env}/{service}/{key}           → append version (write grant)
    GET    /v1/secrets/{env}/{service}                 → list keys
    GET    /v1/secrets/{env}/{service}/{key}/versions  → history + provenance
    POST   /v1/secrets/{env}/{service}/{key}/rewrap    → KEK rotation (one version)
    DELETE /v1/secrets/{env}/{service}/{key}           → soft delete (?purge=1 + admin)
    POST   /v1/batch/{env}/{service}                   → batch fetch
    GET    /v1/namespaces                              → caller's namespaces
    GET    /v1/audit                                   → audit query (audit scope)
    POST   /v1/admin/*                                 → provisioning (admin scope)
    GET    /health, /ready, /metrics, /admin/, /api/docs
"""

import sys
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HTTPException, HyperApp, Response, retention
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.service_identity import ServiceAccessLog, ServiceIdentityAuth
from hyperdjango.body import read_body
from hyperdjango.changefeed import ChangeRecord, install_changefeed, publish
from hyperdjango.clock import utc_now
from hyperdjango.conf import DEFAULTS, get_setting, parse_bool, require_setting
from hyperdjango.database import get_db
from hyperdjango.db import IntegrityError, is_unique_violation
from hyperdjango.identity import has_scope, require_scope
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.logging import logger
from hyperdjango.mtls import MTLSTerminator
from hyperdjango.native import fast_json_dumps
from hyperdjango.openapi import mount_docs
from hyperdjango.ratelimit import RateLimitMiddleware
from hyperdjango.request import Request
from hyperdjango.serviceclient import ServiceClient
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack

from .authz import Caller, NamespaceGrants, check_namespace, load_namespace_grants
from .config import load_hypersecret_config
from .envelope import (
    ALG,
    B64_PATTERN,
    ENCRYPTED_DEK_B64_PATTERN,
    FORMAT,
    KEK_ID_RE,
    KEY_RE,
    NAMESPACE_PATTERN,
    SEGMENT_RE,
)
from .models import (
    SCOPE_ADMIN,
    SCOPE_AUDIT,
    SCOPE_READ,
    SCOPE_WRITE,
    AccessLog,
    Namespace,
    NamespaceGrant,
    Secret,
    SecretVersion,
    ServiceIdentity,
)

# ---------------------------------------------------------------------------
# Configuration: framework settings via `HYPER_<NAME>` env vars; app tunables
# via the HyperSecretConfig authority (`HYPERSECRET_<FIELD>` env / site.toml)
# ---------------------------------------------------------------------------

DEFAULTS["DATABASE_URL"] = app_database_url("hypersecret")
DATABASE_URL = get_setting("DATABASE_URL")

_DEBUG = get_setting("DEBUG")
_config = load_hypersecret_config()

# Ciphertext of MAX_PLAINTEXT_BYTES + nonce + tag, base64-expanded, w/ margin.
_MAX_CIPHERTEXT_B64 = 120_000
# Client metadata is annotation, not payload: cap its serialized JSON (measured
# with the same serializer the app uses everywhere) so a caller cannot smuggle
# bulk data into the store through the metadata column. The cap is a SiteConfig
# knob; keep the module name for the tests and existing references.
_MAX_METADATA_BYTES = _config.max_metadata_bytes

# Metadata keys the server owns — clients cannot set or clear these through a
# secret write; only the server's own flows (expose) do. (rotation_due is an
# indexed column derived from client metadata; expiry_notified is a purely
# server-managed column — see the Secret model.)
SERVER_META_KEYS = frozenset({"exposed", "exposed_at"})
# Keys stripped from client-submitted metadata before it is stored: the
# server-managed metadata keys plus expiry_notified (a column, never metadata).
_CLIENT_STRIPPED_META = SERVER_META_KEYS | {"expiry_notified"}


def _parse_iso(value) -> datetime | None:
    """Parse a client-supplied ISO-8601 rotation_due into a datetime, or None.

    A timezone-naive input is interpreted as UTC (UTC tzinfo attached), so the
    stored value is always tz-aware and compares correctly against the tz-aware
    ``now`` the rotation sweep uses — a naive value would otherwise fire off by
    the writer's session offset.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


async def _enqueue_outbox(namespace: str, key: str, kind: str, metadata: dict) -> None:
    """Announce a change to the hub (platform ``hyperdjango.changefeed``).
    Call INSIDE the transaction of the state change: the record commits with
    it or not at all, and the feed posts it in the order written — one
    secret's changes are written under its row, so a subscriber sees them in
    commit order. Each change is its own record (a minted dedupe key: a
    secret may be exposed twice at one version). Writes nothing when no hub
    is configured."""
    await publish(f"secrets/{namespace}/{key}", kind, metadata)


app = HyperApp(
    title="HyperSecret",
    database=DATABASE_URL,
    debug=_DEBUG,
    # require_setting (not get_setting) so a missing/short session-signing
    # secret fails closed at startup instead of booting on the auto-generated
    # per-process default that would silently break sessions/CSRF/signing across
    # restarts and workers. Set HYPER_SECRET_KEY (stable across seed + server).
    secret_key=require_setting("SECRET_KEY", min_length=32),
    site_config=_config,
)

# Callers present a service identity on every request, so there is no session
# and no CSRF layer. The per-IP request cap: a public secrets endpoint is
# otherwise an open invitation to mint unbounded audit rows + metric labels
# with grammar-valid anonymous spam. The default is deliberately high (see
# config) so it never shapes the steady service-to-service polling this API is
# built for. No CORS policy: browsers are not a client, so cross-origin access
# stays denied by default.
use_web_stack(
    app,
    WebProfile.API,
    rate_limit=RateLimitMiddleware(
        max_requests=_config.rate_limit_requests,
        window_seconds=_config.rate_limit_window_seconds,
        policy_name="hypersecret",
    ),
)

NAMESPACE_ACCESS = CounterVec(
    "hypersecret_namespace_access_total",
    "Secret accesses per namespace and outcome (namespace cardinality is "
    "bounded by your deployment).",
    ("namespace", "outcome"),
)


def _meter_namespace(row: AccessLog, caller: Caller | None) -> None:
    """Count one access per namespace — only a namespace the caller holds.

    NAMESPACE_ACCESS carries the namespace NAME as a metric label, so its
    cardinality must stay bounded by the deployment's provisioned namespaces.
    An unauthenticated or ungranted request names an attacker-chosen path
    segment, which must never mint a new label pair. The access row itself
    still records the true namespace — that table is bounded by audit
    retention and the app-wide rate limit, not by label count.
    """
    if (
        caller is not None
        and row.namespace
        and row.namespace in caller.grants.namespace_ids
    ):
        NAMESPACE_ACCESS.inc_tuple((row.namespace, row.outcome))


# The access trail and the service-identity authority. Every access —
# including denials — writes one access row through the platform's batched
# writer (``install`` registers the periodic flush and the shutdown drain);
# every row also counts in hyperdjango_service_access_total{action, outcome}.
# The authority resolves a bearer token or mTLS client certificate to a
# principal carrying its namespace grants, cached per identity for
# grant_cache_ttl_seconds seconds, and audits its own denials.
_access = ServiceAccessLog(
    AccessLog,
    flush_interval_seconds=_config.audit_flush_interval_seconds,
    flush_batch=_config.audit_flush_batch,
    observe=_meter_namespace,
)
_access.install(app)
_auth: ServiceIdentityAuth[ServiceIdentity, NamespaceGrants] = ServiceIdentityAuth(
    ServiceIdentity,
    grants=load_namespace_grants,
    access_log=_access,
    cache_ttl_seconds=_config.grant_cache_ttl_seconds,
)
#: Change records to the HyperManager hub, drained in order by this job
#: queue's idle workers (any process; one drain at a time). Started with the
#: app, readiness under the queue's name, stopped with it.
_outbound = JobQueue(app.db, name="hypersecret.outbound")
_outbound.install(app)
install_changefeed(
    _outbound,
    client=(
        ServiceClient(_config.manager_url, token=_config.manager_token)
        if _config.manager_url
        else None
    ),
)

_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    # The metric bodies expose namespace names and per-namespace access
    # volume: the platform's one /metrics, admitted by the scrape token
    # (TELEMETRY_SCRAPE_TOKEN) or a service identity holding the `metrics`
    # scope; anything else is the unified 404, recorded in the security log
    # and as this service's own metrics/denied access row.
    app.mount_metrics(_telemetry.prometheus_sink.handler, identities=_auth)


# ---------------------------------------------------------------------------
# Gate: authn + scope + grant — fails closed, and every denial is audited
# ---------------------------------------------------------------------------


async def _audit(
    request, caller: Caller, *, namespace="", key="", version=0, action, outcome
):
    """One access row for ``caller``'s ``action``: its true outcome."""
    await _access.record(
        request,
        action=action,
        outcome=outcome,
        principal=caller,
        namespace=namespace,
        key=key,
        version=version,
    )


async def _gate(request, *, scope, action, namespace=None, write=False, key=""):
    """Authenticate + authorize or raise; the authority audits the denial."""
    check = None
    if namespace is not None:

        def check(caller: Caller) -> None:
            check_namespace(caller, namespace, write=write)

    return await _auth.gate(
        request,
        action=action,
        scope=scope,
        check=check,
        namespace=namespace or "",
        key=key,
    )


async def _audit_invalid(request, caller, *, action, namespace="", key=""):
    """Audit a post-gate input rejection (a 400/404-class client error) under
    outcome ``invalid``.

    The audit contract (ARCHITECTURE §6/§11) records EVERY access, including one
    rejected for bad input — otherwise a caller can probe the API without
    leaving a trail. Route handlers call this from their own validation
    ``except`` block so the row lands on a clean connection, mirroring
    put_secret's original inline pattern in one shared, gate-adjacent helper."""
    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        action=action,
        outcome="invalid",
    )


def _validate_slot_or_400(env: str, service: str, key: str = "x") -> str:
    """Return 'env/service' after grammar validation (shared with envelope.py)."""
    if not (SEGMENT_RE.match(env) and SEGMENT_RE.match(service)):
        raise HTTPException(400, "Invalid namespace segment")
    if not KEY_RE.match(key):
        raise HTTPException(400, "Invalid secret key name")
    return f"{env}/{service}"


def _query_flag(request: Request, name: str) -> bool:
    """A yes/no query parameter, read by the platform's one parser
    (``conf.parse_bool``). Absent is no; ``?purge=true`` is yes (it used to
    be read as no, because only ``1`` counted -- a soft delete where a purge
    was asked for); a spelling the parser does not know is a 400 by name."""
    raw = request.query(name)
    if raw is None:
        return False
    try:
        return parse_bool(raw)
    except ValueError as exc:
        raise HTTPException(400, f"{name}: {exc}") from None


async def _load_secret(namespace_id: int, key: str) -> Secret | None:
    return await Secret.objects.filter(namespace_id=namespace_id, key=key).first()


# ── Request bodies ───────────────────────────────────────────────────────────
#
# Each body is read with ``read_body`` INSIDE the handler's audited ``try``,
# not as a typed parameter: the audit contract records every access, a refused
# body included, and a parameter is refused before the handler — and its
# ``_audit_invalid`` — ever runs. The grammar is the crypto authority's
# (envelope.py), so the client and the server agree on every field.

_KekId = Annotated[str, VField(pattern=KEK_ID_RE.pattern)]
#: A positive version number; strict, so ``"1"`` is refused, not coerced.
_Version = Annotated[int, VField(ge=1, strict=True)]


class BatchBody(ValidatedModel):
    keys: list[Annotated[str, VField(pattern=KEY_RE.pattern)]] = VField(
        min_length=1, max_length=_config.batch_max_keys
    )


class EnvelopeBody(ValidatedModel):
    """A sealed version to store: the envelope plus its version and metadata."""

    format: Literal[FORMAT]
    alg: Literal[ALG]
    ciphertext: str = VField(
        min_length=1, max_length=_MAX_CIPHERTEXT_B64, pattern=B64_PATTERN
    )
    # Exactly the wire size of a wrapped DEK: a short or long blob is a bug or
    # an attempt to brick the version, never a valid envelope.
    encrypted_dek: str = VField(pattern=ENCRYPTED_DEK_B64_PATTERN)
    kek_id: _KekId
    version: _Version
    metadata: dict[str, JSONValue] = VField(default_factory=dict)


class RewrapBody(ValidatedModel):
    encrypted_dek: str = VField(pattern=ENCRYPTED_DEK_B64_PATTERN)
    kek_id: _KekId
    version: _Version


class VersionBody(ValidatedModel):
    version: _Version


class NamespaceBody(ValidatedModel):
    name: str = VField(pattern=NAMESPACE_PATTERN)
    kek_id: _KekId
    description: str = ""
    owner: str = ""


class KekBody(ValidatedModel):
    kek_id: _KekId


class GrantBody(ValidatedModel):
    identity: str
    namespace: str
    read: bool = VField(default=True, strict=True)
    write: bool = VField(default=False, strict=True)


def _refused(exc: HTTPException | ValidationError | ValidationErrors) -> bool:
    """Whether a handler's validation ``except`` is looking at a refused input
    — a body that did not validate, or a 400 — which it audits as ``invalid``."""
    return not isinstance(exc, HTTPException) or exc.status_code == 400


def _int_param_or_400(value: str, field: str) -> int:
    """Parse a query int STRICTLY (ASCII digits only), or 400.

    ``str.isdigit()`` is True for Unicode digit forms like ``"²"`` that
    ``int()`` then refuses — parsing on ``isdigit()`` alone 500s on such input.
    Requiring ASCII closes that, and a non-numeric value is a client error
    (400), never a silent fall-through to a default.
    """
    if not (value.isascii() and value.isdigit()):
        raise HTTPException(400, f"Invalid {field!r} (want a non-negative integer)")
    return int(value)


def _version_dict(sv: SecretVersion, namespace: str, key: str) -> JSONObject:
    return {
        "namespace": namespace,
        "key": key,
        "version": sv.version,
        "format": FORMAT,
        "alg": sv.alg,
        "kek_id": sv.kek_id,
        "ciphertext": sv.ciphertext,
        "encrypted_dek": sv.encrypted_dek,
        "created_at": sv.created_at.isoformat(),
        "created_by": sv.created_by,
    }


# ---------------------------------------------------------------------------
# Read path
# ---------------------------------------------------------------------------


@app.get("/")
async def root(request):
    return Response.json({"service": "hypersecret", "api": "/v1", "docs": "/api/docs"})


@app.get("/v1/secrets/{env}/{service}/{key}")
async def fetch_secret(request, env: str, service: str, key: str):
    """Fetch the envelope for a secret.

    ``?version=N`` pins a historical version (rollback); ``?known_version=N``
    returns 304 with no body when the caller already has the latest —
    steady-state pollers cost one indexed lookup and no payload bytes.
    """
    namespace = _validate_slot_or_400(env, service, key)
    caller = await _gate(
        request, scope=SCOPE_READ, action="read", namespace=namespace, key=key
    )

    secret = await _load_secret(caller.grants.namespace_ids[namespace], key)
    # A soft-deleted secret reads as 404 for everyone EXCEPT an admin who
    # explicitly opts in (?include_deleted=1) — the envelope of a deleted
    # secret must not leak to an ordinary reader, but KEK rotation needs to
    # fetch it to rewrap the retained versions.
    allow_deleted = _query_flag(request, "include_deleted") and has_scope(
        caller.scopes, SCOPE_ADMIN
    )
    if (
        secret is None
        or secret.current_version == 0
        or (secret.deleted_at is not None and not allow_deleted)
    ):
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            action="read",
            outcome="not_found",
        )
        raise HTTPException(404, "Secret not found")

    pinned = request.query("version")
    if pinned:
        try:
            version = _int_param_or_400(pinned, "version")
            if version < 1:
                raise HTTPException(400, "Invalid 'version' (want a positive integer)")
        except HTTPException:
            await _audit_invalid(
                request, caller, action="read", namespace=namespace, key=key
            )
            raise
    else:
        version = secret.current_version

    known = request.query("known_version")
    if pinned is None and known:
        try:
            known_version = _int_param_or_400(known, "known_version")
        except HTTPException:
            await _audit_invalid(
                request, caller, action="read", namespace=namespace, key=key
            )
            raise
    else:
        known_version = None
    if known_version is not None and known_version == version:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="read",
            outcome="not_modified",
        )
        return Response(b"", status=304)

    sv = await SecretVersion.objects.filter(
        secret_id=secret.id, version=version
    ).first()
    if sv is None:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="read",
            outcome="not_found",
        )
        raise HTTPException(404, "Version not found")

    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        version=version,
        action="read",
        outcome="ok",
    )
    payload = _version_dict(sv, namespace, key)
    payload["current_version"] = secret.current_version
    payload["metadata"] = secret.metadata
    return Response.json(payload)


@app.get("/v1/secrets/{env}/{service}")
async def list_keys(request, env: str, service: str):
    """List keys in a namespace — drives secrets_run discovery.

    Soft-deleted secrets are hidden by default. ``?include_deleted=1`` (admin
    scope) additionally lists soft-deleted-but-retained keys so KEK rotation
    (rewrap) can cover every version an operator can still revive.
    """
    namespace = _validate_slot_or_400(env, service)
    caller = await _gate(request, scope=SCOPE_READ, action="list", namespace=namespace)
    include_deleted = _query_flag(request, "include_deleted")
    if include_deleted:
        try:
            require_scope(caller.scopes, SCOPE_ADMIN)
        except HTTPException:
            await _audit(
                request,
                caller,
                namespace=namespace,
                action="list",
                outcome="denied",
            )
            raise
    filters = {"namespace_id": caller.grants.namespace_ids[namespace]}
    if not include_deleted:
        filters["deleted_at"] = None
    secrets = await Secret.objects.filter(**filters).order_by("key").all()
    await _audit(
        request,
        caller,
        namespace=namespace,
        action="list",
        outcome="ok",
    )
    return Response.json(
        {
            "namespace": namespace,
            "keys": [
                {
                    "key": s.key,
                    "current_version": s.current_version,
                    "updated_at": s.updated_at.isoformat(),
                    "deleted": s.deleted_at is not None,
                    "metadata": s.metadata,
                }
                for s in secrets
                if s.current_version > 0
            ],
        }
    )


@app.get("/v1/secrets/{env}/{service}/{key}/versions")
async def list_versions(request, env: str, service: str, key: str):
    """Version history with provenance — envelopes omitted (fetch pins them)."""
    namespace = _validate_slot_or_400(env, service, key)
    caller = await _gate(
        request, scope=SCOPE_READ, action="versions", namespace=namespace, key=key
    )
    secret = await _load_secret(caller.grants.namespace_ids[namespace], key)
    if secret is None:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            action="versions",
            outcome="not_found",
        )
        raise HTTPException(404, "Secret not found")
    versions = (
        await SecretVersion.objects.filter(secret_id=secret.id)
        .order_by("-version")
        .all()
    )
    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        action="versions",
        outcome="ok",
    )
    return Response.json(
        {
            "namespace": namespace,
            "key": key,
            "current_version": secret.current_version,
            "deleted_at": secret.deleted_at.isoformat() if secret.deleted_at else None,
            "versions": [
                {
                    "version": v.version,
                    "alg": v.alg,
                    "kek_id": v.kek_id,
                    "created_at": v.created_at.isoformat(),
                    "created_by": v.created_by,
                    "rewrapped_at": v.rewrapped_at.isoformat()
                    if v.rewrapped_at
                    else None,
                    "rewrapped_by": v.rewrapped_by,
                }
                for v in versions
            ],
        }
    )


@app.post("/v1/batch/{env}/{service}")
async def batch_fetch(request, env: str, service: str):
    """Fetch many envelopes in one round trip. Missing keys map to null."""
    namespace = _validate_slot_or_400(env, service)
    # action="batch_read" on the gate too, so a gate denial and the per-key rows
    # below share one action taxonomy instead of a gate "read" vs per-key
    # "batch_read" split.
    caller = await _gate(
        request, scope=SCOPE_READ, action="batch_read", namespace=namespace
    )
    # A refused body / key list is audited under the same batch_read action
    # before the 400 propagates.
    try:
        keys = (await read_body(request, BatchBody)).keys
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit_invalid(
                request, caller, action="batch_read", namespace=namespace
            )
        raise

    ns_id = caller.grants.namespace_ids[namespace]
    secrets = {
        s.key: s
        for s in await Secret.objects.filter(
            namespace_id=ns_id, key__in=keys, deleted_at=None
        ).all()
    }
    live = [s for s in secrets.values() if s.current_version > 0]
    sv_by_secret = {}
    if live:
        # ``version__in`` is a cross-product across all live secrets, so a
        # retained OLDER version of secret A can match secret B's
        # current_version and be returned too. Keep only the row that is each
        # secret's OWN current version, keyed by secret_id — a bare
        # last-write-wins here would let a stale row overwrite the current one
        # and report an existing secret as null (SecretNotFound downstream).
        current_by_id = {s.id: s.current_version for s in live}
        for sv in await SecretVersion.objects.filter(
            secret_id__in=[s.id for s in live],
            version__in=[s.current_version for s in live],
        ).all():
            if sv.version == current_by_id.get(sv.secret_id):
                sv_by_secret[sv.secret_id] = sv

    out: dict[str, dict | None] = {}
    for k in keys:
        secret = secrets.get(k)
        sv = sv_by_secret.get(secret.id) if secret else None
        if secret is not None and sv is not None:
            entry = _version_dict(sv, namespace, k)
            entry["metadata"] = secret.metadata
            out[k] = entry
            outcome, version = "ok", sv.version
        else:
            out[k] = None
            outcome, version = "not_found", 0
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=k,
            version=version,
            action="batch_read",
            outcome=outcome,
        )
    return Response.json({"namespace": namespace, "secrets": out})


@app.get("/v1/namespaces")
async def list_namespaces(request):
    """Namespaces this identity holds grants for (from the cached snapshot)."""
    caller = await _gate(request, scope=SCOPE_READ, action="namespaces")
    await _audit(request, caller, action="namespaces", outcome="ok")
    return Response.json(
        {
            "namespaces": [
                {"name": name, "read": rw[0], "write": rw[1]}
                for name, rw in sorted(caller.grants.namespaces.items())
            ]
        }
    )


# ---------------------------------------------------------------------------
# Write path
# ---------------------------------------------------------------------------


class _VersionConflict(Exception):
    """Optimistic-concurrency conflict detected inside the write transaction.

    Raised to roll the transaction back (dropping any just-created empty
    Secret row) so the conflict audit row is written only AFTER the block
    exits, on a clean connection. Auditing inside the doomed transaction can
    trip the batched flush, whose bulk_create — carrying buffered rows from
    unrelated requests — would then be discarded with the rollback.
    """

    def __init__(self, expected: int):
        self.expected = expected


@app.post("/v1/secrets/{env}/{service}/{key}")
async def put_secret(request, env: str, service: str, key: str):
    """Append an immutable version (create, update, and rotation are all this).

    The client seals against ``current_version + 1`` and sends that number;
    a mismatch is a 409 — optimistic concurrency, and the AAD a future reader
    verifies is exactly the version the writer sealed.
    """
    namespace = _validate_slot_or_400(env, service, key)
    caller = await _gate(
        request,
        scope=SCOPE_WRITE,
        action="write",
        namespace=namespace,
        write=True,
        key=key,
    )
    # Post-gate 400-class validation failures are audited with outcome
    # "invalid" (the audit contract: every access, including a rejected one,
    # produces a row) before the client-facing 400 propagates.
    try:
        body = await read_body(request, EnvelopeBody)
        ciphertext = body.ciphertext
        encrypted_dek = body.encrypted_dek
        kek_id = body.kek_id
        version = body.version
        metadata = body.metadata
        # Measure with the framework serializer the app emits everywhere
        # (fast_json_dumps returns bytes) rather than stdlib json, so the byte
        # cap matches what the store actually persists.
        if len(fast_json_dumps(metadata)) > _MAX_METADATA_BYTES:
            raise HTTPException(
                400,
                f"Field 'metadata' exceeds the {_MAX_METADATA_BYTES}-byte "
                "serialized-JSON limit",
            )

        ns_id = caller.grants.namespace_ids[namespace]
        ns = await Namespace.objects.filter(id=ns_id).first()
        if kek_id != ns.kek_id:
            raise HTTPException(
                400,
                f"Envelope sealed under kek_id {kek_id!r} but namespace expects "
                f"{ns.kek_id!r} — refresh your KEK",
            )
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit(
                request,
                caller,
                namespace=namespace,
                key=key,
                action="write",
                outcome="invalid",
            )
        raise

    # Client metadata can never touch server-managed keys (exposure /
    # expiry flags): a write-scoped caller must not be able to clear an
    # `exposed` marking or suppress an `expired` event by rotating.
    client_meta = {k: v for k, v in metadata.items() if k not in _CLIENT_STRIPPED_META}

    db = get_db()
    try:
        async with db.transaction():
            # Lock the Secret row (if it exists) so concurrent writers to the
            # same key serialize on the version check instead of racing into a
            # duplicate-version IntegrityError.
            secret = (
                await Secret.objects.filter(namespace_id=ns_id, key=key)
                .select_for_update()
                .first()
            )
            if secret is None:
                secret = Secret(namespace_id=ns_id, key=key, metadata=client_meta)
                await secret.save()
            expected = secret.current_version + 1
            if version != expected:
                raise _VersionConflict(expected)
            sv = SecretVersion(
                secret_id=secret.id,
                version=version,
                alg=ALG,
                kek_id=kek_id,
                ciphertext=ciphertext,
                encrypted_dek=encrypted_dek,
                created_by=caller.name,
            )
            await sv.save()
            # Merge: preserve server-managed keys already on the row, overlay
            # the caller's non-reserved keys.
            merged = {k: v for k, v in secret.metadata.items() if k in SERVER_META_KEYS}
            merged.update(client_meta)
            # Derive the indexed rotation_due column from client metadata; a
            # new version re-arms the expiry notification.
            await Secret.objects.filter(id=secret.id).update(
                current_version=version,
                deleted_at=None,
                metadata=merged,
                rotation_due=_parse_iso(client_meta.get("rotation_due")),
                expiry_notified=False,
            )
            # Same transaction as the version write: the notification can't be
            # lost between commit and post.
            await _enqueue_outbox(
                namespace,
                key,
                "created" if version == 1 else "rotated",
                {"version": version, "kek_id": kek_id},
            )
    except _VersionConflict as conflict:
        # Audited here, after the transaction has rolled back, so the audit
        # write lands on a clean connection and never rides the doomed one.
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="write",
            outcome="conflict",
        )
        raise HTTPException(
            409, f"Version conflict: expected {conflict.expected}, got {version}"
        ) from None
    except IntegrityError as exc:
        # First-write race (two creators, unique namespace_id+key) that the row
        # lock can't cover surfaces as a unique violation. This insert also rides
        # FK/not-null constraints, so narrow the typed IntegrityError to the
        # unique case and re-raise every other one as the real fault it is.
        if not is_unique_violation(exc):
            raise
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="write",
            outcome="conflict",
        )
        raise HTTPException(
            409, f"Version conflict on {namespace}/{key} — retry"
        ) from None

    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        version=version,
        action="write",
        outcome="ok",
    )
    return Response.json(
        {"namespace": namespace, "key": key, "version": version}, status=201
    )


@app.post("/v1/secrets/{env}/{service}/{key}/rewrap")
async def rewrap_secret(request, env: str, service: str, key: str):
    """KEK rotation: replace one version's wrapped DEK.

    The payload ciphertext is never touched — the wrapped DEK is the only
    mutable column on a stored version, and every rewrap is audited.
    """
    namespace = _validate_slot_or_400(env, service, key)
    caller = await _gate(
        request,
        scope=SCOPE_WRITE,
        action="rewrap",
        namespace=namespace,
        write=True,
        key=key,
    )
    # A refused body is audited (outcome invalid) before the client-facing 400
    # propagates — and an oversized/undersized encrypted_dek must never
    # overwrite a good wrapped DEK in place, so RewrapBody holds its exact size.
    try:
        body = await read_body(request, RewrapBody)
        encrypted_dek = body.encrypted_dek
        kek_id = body.kek_id
        version = body.version
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit_invalid(
                request, caller, action="rewrap", namespace=namespace, key=key
            )
        raise

    # Rewrap deliberately loads the secret WITHOUT a deleted_at filter: KEK
    # rotation must cover soft-deleted-but-retained secrets, else a revived
    # secret's earlier versions become undecryptable once the old KEK is retired.
    secret = await _load_secret(caller.grants.namespace_ids[namespace], key)
    if secret is None:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="rewrap",
            outcome="not_found",
        )
        raise HTTPException(404, "Secret not found")
    db = get_db()
    version_missing = False
    async with db.transaction():
        # Lock the version and capture the prior (encrypted_dek, kek_id) so the
        # rewrap retains a one-deep undo: a bad rewrap can be rolled back to the
        # immediately-preceding wrapped DEK instead of bricking the version.
        sv = (
            await SecretVersion.objects.filter(secret_id=secret.id, version=version)
            .select_for_update()
            .first()
        )
        if sv is not None:
            await SecretVersion.objects.filter(id=sv.id).update(
                encrypted_dek=encrypted_dek,
                kek_id=kek_id,
                prev_encrypted_dek=sv.encrypted_dek,
                prev_kek_id=sv.kek_id,
                rewrapped_at=utc_now(),
                rewrapped_by=caller.name,
            )
            await _enqueue_outbox(
                namespace, key, "rewrapped", {"version": version, "kek_id": kek_id}
            )
        else:
            # No matching version — nothing was written, so this empty
            # transaction commits harmlessly and the not_found row is audited
            # below on a clean connection (never inside a doomed transaction).
            version_missing = True
    if version_missing:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="rewrap",
            outcome="not_found",
        )
        raise HTTPException(404, "Version not found")

    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        version=version,
        action="rewrap",
        outcome="ok",
    )
    return Response.json({"namespace": namespace, "key": key, "version": version})


@app.post("/v1/secrets/{env}/{service}/{key}/rewrap/undo")
async def undo_rewrap(request, env: str, service: str, key: str):
    """Roll one version's wrapped DEK back to the pair the last rewrap replaced.

    Every rewrap retains the immediately-preceding ``(encrypted_dek, kek_id)``
    (the one-deep undo columns). A rewrap that wrote an unusable blob — a bug or
    a compromised rotation — would otherwise brick the version, since the payload
    ciphertext can only be decrypted with a DEK wrapped under a KEK a client
    holds. This admin-scoped, audited path swaps the current pair back to the
    retained one and clears the undo slot (one-shot; a second undo has nothing to
    restore). The restored ``kek_id`` is deliberately NOT checked against the
    namespace's current KEK — recovery means going back to the prior generation.
    """
    namespace = _validate_slot_or_400(env, service, key)
    caller = await _gate(
        request,
        scope=SCOPE_ADMIN,
        action="rewrap_undo",
        namespace=namespace,
        write=True,
        key=key,
    )
    try:
        version = (await read_body(request, VersionBody)).version
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit_invalid(
                request, caller, action="rewrap_undo", namespace=namespace, key=key
            )
        raise

    # No deleted_at filter: undo must reach a soft-deleted-but-retained secret's
    # versions too, exactly like rewrap.
    secret = await _load_secret(caller.grants.namespace_ids[namespace], key)
    if secret is None:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="rewrap_undo",
            outcome="not_found",
        )
        raise HTTPException(404, "Secret not found")

    db = get_db()
    restored_kek_id = ""
    outcome = ""
    async with db.transaction():
        sv = (
            await SecretVersion.objects.filter(secret_id=secret.id, version=version)
            .select_for_update()
            .first()
        )
        if sv is None:
            outcome = "not_found"
        elif not sv.prev_encrypted_dek:
            # The version was never rewrapped (or its undo slot is already
            # spent) — there is no retained pair to restore.
            outcome = "invalid"
        else:
            restored_kek_id = sv.prev_kek_id
            await SecretVersion.objects.filter(id=sv.id).update(
                encrypted_dek=sv.prev_encrypted_dek,
                kek_id=sv.prev_kek_id,
                prev_encrypted_dek="",
                prev_kek_id="",
                rewrapped_at=utc_now(),
                rewrapped_by=caller.name,
            )
            await _enqueue_outbox(
                namespace,
                key,
                "rewrapped",
                {"version": version, "kek_id": restored_kek_id, "undo": True},
            )
    if outcome == "not_found":
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="rewrap_undo",
            outcome="not_found",
        )
        raise HTTPException(404, "Version not found")
    if outcome == "invalid":
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            version=version,
            action="rewrap_undo",
            outcome="invalid",
        )
        raise HTTPException(409, "No retained wrapped DEK to restore for this version")

    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        version=version,
        action="rewrap_undo",
        outcome="ok",
    )
    return Response.json(
        {
            "namespace": namespace,
            "key": key,
            "version": version,
            "kek_id": restored_kek_id,
        }
    )


@app.delete("/v1/secrets/{env}/{service}/{key}")
async def delete_secret(request, env: str, service: str, key: str):
    """Soft delete (default) or hard purge (``?purge=1``, admin scope)."""
    namespace = _validate_slot_or_400(env, service, key)
    purge = _query_flag(request, "purge")
    caller = await _gate(
        request,
        scope=SCOPE_WRITE,
        action="purge" if purge else "delete",
        namespace=namespace,
        write=True,
        key=key,
    )
    if purge:
        # Admin scope is checked AFTER the write-grant gate; audit its denial
        # too so a purge attempt without admin scope leaves a trail.
        try:
            require_scope(caller.scopes, SCOPE_ADMIN)
        except HTTPException:
            await _audit(
                request,
                caller,
                namespace=namespace,
                key=key,
                action="purge",
                outcome="denied",
            )
            raise

    secret = await _load_secret(caller.grants.namespace_ids[namespace], key)
    if secret is None:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            action="purge" if purge else "delete",
            outcome="not_found",
        )
        raise HTTPException(404, "Secret not found")

    db = get_db()
    async with db.transaction():
        if purge:
            await SecretVersion.objects.filter(secret_id=secret.id).delete()
            await Secret.objects.filter(id=secret.id).delete()
        else:
            await Secret.objects.filter(id=secret.id).update(deleted_at=utc_now())
        await _enqueue_outbox(
            namespace,
            key,
            "purged" if purge else "deleted",
            {"version": secret.current_version},
        )

    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        version=secret.current_version,
        action="purge" if purge else "delete",
        outcome="ok",
    )
    return Response.json({"deleted": True, "purged": purge})


@app.post("/v1/secrets/{env}/{service}/{key}/expose")
async def mark_exposed(request, env: str, service: str, key: str):
    """Mark a secret as exposed/compromised (admin scope).

    The secret keeps serving — killing it outright would turn an incident
    into an outage — but the marking lands in its metadata, the audit
    trail, and a change event, so subscribers and operators rotate it
    immediately.
    """
    namespace = _validate_slot_or_400(env, service, key)
    caller = await _gate(
        request,
        scope=SCOPE_ADMIN,
        action="expose",
        namespace=namespace,
        write=True,
        key=key,
    )
    ns_id = caller.grants.namespace_ids[namespace]
    db = get_db()
    current_version = 0
    secret_missing = False
    async with db.transaction():
        # Lock the row for the read-modify-write so a concurrent expose or
        # rotation cannot overwrite the merged metadata (lost update) — same
        # locking shape as put_secret's version check.
        secret = (
            await Secret.objects.filter(namespace_id=ns_id, key=key)
            .select_for_update()
            .first()
        )
        if secret is None:
            # Empty transaction commits harmlessly; the not_found row is audited
            # below on a clean connection, never inside a doomed transaction.
            secret_missing = True
        else:
            current_version = secret.current_version
            metadata = dict(secret.metadata)
            metadata["exposed"] = True
            metadata["exposed_at"] = utc_now().isoformat()
            await Secret.objects.filter(id=secret.id).update(metadata=metadata)
            await _enqueue_outbox(
                namespace, key, "exposed", {"version": secret.current_version}
            )
    if secret_missing:
        await _audit(
            request,
            caller,
            namespace=namespace,
            key=key,
            action="expose",
            outcome="not_found",
        )
        raise HTTPException(404, "Secret not found")
    await _audit(
        request,
        caller,
        namespace=namespace,
        key=key,
        version=current_version,
        action="expose",
        outcome="ok",
    )
    return Response.json({"namespace": namespace, "key": key, "exposed": True})


# ---------------------------------------------------------------------------
# Audit query
# ---------------------------------------------------------------------------


# The access trail (audit scope). Buffered rows are written before the read so
# auditors always read their own era.
_auth.mount_access_log_query(
    app,
    path="/v1/audit",
    scope=SCOPE_AUDIT,
    filters=("namespace", "key", "identity", "action", "outcome"),
    columns=("namespace", "key", "version"),
)


# ---------------------------------------------------------------------------
# Admin provisioning API (admin scope) — namespaces, identities, grants
# ---------------------------------------------------------------------------


@app.post("/v1/admin/namespaces")
async def create_namespace(request):
    caller = await _gate(request, scope=SCOPE_ADMIN, action="admin_namespace")
    try:
        body = await read_body(request, NamespaceBody)
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit_invalid(request, caller, action="admin_namespace")
        raise
    name = body.name
    kek_id = body.kek_id

    ns = Namespace(
        name=name, kek_id=kek_id, description=body.description, owner=body.owner
    )
    # The unique(name) constraint is the source of truth: catch its violation
    # (rather than an exists-check-then-insert that races two concurrent creates
    # into a raw 500) and report a clean 409. name is the only constraint this
    # insert can trip, so the typed IntegrityError is always the duplicate race.
    try:
        await ns.save()
    except IntegrityError:
        await _audit(
            request,
            caller,
            namespace=name,
            action="admin_namespace",
            outcome="conflict",
        )
        raise HTTPException(409, "Namespace already exists") from None
    await _audit(
        request,
        caller,
        namespace=name,
        action="admin_namespace",
        outcome="ok",
    )
    return Response.json({"name": name, "kek_id": kek_id}, status=201)


@app.post("/v1/admin/namespaces/{env}/{service}/kek")
async def set_namespace_kek(request, env: str, service: str):
    """Declare the namespace's current KEK generation.

    New writes must seal under this kek_id; called after every version has
    been rewrapped so stale-KEK provisioning is rejected at write time.
    """
    namespace = _validate_slot_or_400(env, service)
    caller = await _gate(request, scope=SCOPE_ADMIN, action="admin_kek")
    try:
        kek_id = (await read_body(request, KekBody)).kek_id
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit_invalid(
                request, caller, action="admin_kek", namespace=namespace
            )
        raise
    updated = await Namespace.objects.filter(name=namespace).update(kek_id=kek_id)
    if not updated:
        await _audit(
            request,
            caller,
            namespace=namespace,
            action="admin_kek",
            outcome="not_found",
        )
        raise HTTPException(404, "Namespace not found")
    await _audit(
        request,
        caller,
        namespace=namespace,
        action="admin_kek",
        outcome="ok",
    )
    return Response.json({"name": namespace, "kek_id": kek_id})


# Identity provisioning is the platform's: mint (the raw token appears in the
# mint response only; a revoked name comes back only with an explicit, audited
# `reactivate`), revoke, and rotate with an overlap so a fleet rolls a token
# without an outage. Each writes one access row naming the identity in `key`.
_auth.mount_identity_admin(
    app,
    prefix="/v1/admin/identities",
    scope=SCOPE_ADMIN,
    default_scopes=SCOPE_READ,
    target_field="key",
)


@app.post("/v1/admin/grants")
async def upsert_grant(request):
    caller = await _gate(request, scope=SCOPE_ADMIN, action="admin_grant")
    # A refused body — malformed, not an object, a field of the wrong type — is
    # audited (outcome invalid) before the 400 propagates.
    try:
        body = await read_body(request, GrantBody)
    except (HTTPException, ValidationError, ValidationErrors) as exc:
        if _refused(exc):
            await _audit_invalid(request, caller, action="admin_grant")
        raise
    identity_name, namespace_name = body.identity, body.namespace
    identity = await ServiceIdentity.objects.filter(name=identity_name).first()
    ns = await Namespace.objects.filter(name=namespace_name).first()
    if identity is None or ns is None:
        await _audit(
            request,
            caller,
            namespace=namespace_name,
            key=identity_name,
            action="admin_grant",
            outcome="not_found",
        )
        raise HTTPException(404, "Identity or namespace not found")
    can_read = body.read
    can_write = body.write

    existing = await NamespaceGrant.objects.filter(
        identity_id=identity.id, namespace_id=ns.id
    ).first()
    if existing is not None:
        await NamespaceGrant.objects.filter(id=existing.id).update(
            can_read=can_read, can_write=can_write, granted_by=caller.name
        )
    else:
        # Two concurrent first-grants race past the exists-check above and both
        # insert; the unique(identity_id, namespace_id) constraint catches the
        # loser — surface a clean 409 (retry lands on the update branch) instead
        # of a raw 500.
        try:
            await NamespaceGrant(
                identity_id=identity.id,
                namespace_id=ns.id,
                can_read=can_read,
                can_write=can_write,
                granted_by=caller.name,
            ).save()
        except IntegrityError as exc:
            # This insert can trip the unique(identity_id, namespace_id) pair OR
            # an FK — a concurrent revoke/delete of the identity or namespace
            # between the loads above and here. Narrow to the unique race for the
            # 409; a vanished FK target is a real error and re-raises.
            if not is_unique_violation(exc):
                raise
            await _audit(
                request,
                caller,
                namespace=namespace_name,
                key=identity_name,
                action="admin_grant",
                outcome="conflict",
            )
            raise HTTPException(409, "Concurrent grant create — retry") from None
    _auth.invalidate(identity.id)
    await _audit(
        request,
        caller,
        namespace=namespace_name,
        key=identity_name,
        action="admin_grant",
        outcome="ok",
    )
    return Response.json(
        {
            "identity": identity_name,
            "namespace": namespace_name,
            "read": can_read,
            "write": can_write,
        }
    )


@app.get("/v1/admin/grants")
async def review_grants(request):
    """Access review: which identities can touch a namespace (and vice versa)."""
    caller = await _gate(request, scope=SCOPE_ADMIN, action="admin_review")
    qs = NamespaceGrant.objects
    namespace_name = request.query("namespace")
    if namespace_name:
        ns = await Namespace.objects.filter(name=namespace_name).first()
        if ns is None:
            await _audit(
                request,
                caller,
                namespace=namespace_name,
                action="admin_review",
                outcome="not_found",
            )
            raise HTTPException(404, "Namespace not found")
        qs = qs.filter(namespace_id=ns.id)
    grants = await qs.all()

    identities = (
        {
            i.id: i.name
            for i in await ServiceIdentity.objects.filter(
                id__in=[g.identity_id for g in grants]
            ).all()
        }
        if grants
        else {}
    )
    namespaces = (
        {
            n.id: n.name
            for n in await Namespace.objects.filter(
                id__in=[g.namespace_id for g in grants]
            ).all()
        }
        if grants
        else {}
    )

    await _audit(request, caller, action="admin_review", outcome="ok")
    return Response.json(
        {
            "grants": [
                {
                    "identity": identities.get(g.identity_id, "?"),
                    "namespace": namespaces.get(g.namespace_id, "?"),
                    "read": g.can_read,
                    "write": g.can_write,
                    "granted_by": g.granted_by,
                }
                for g in grants
            ]
        }
    )


# ---------------------------------------------------------------------------
# Lifecycle: retention sweep on the thread-based scheduler + audit drain.
# The scheduler runs in its own thread with its own workers, so it is
# independent of whichever event loops the native server uses for requests.
# ---------------------------------------------------------------------------


async def _purge_if_still_expired(secret, namespace: str, cutoff: datetime) -> bool:
    """Hard-purge one soft-deleted secret inside its own transaction, but only
    if it STILL matches ``deleted_at < cutoff`` under a row lock. Returns True
    iff it was purged.

    A concurrent ``put_secret`` can revive the secret (``deleted_at=None`` + a
    new version) between the sweep's snapshot and this transaction. The re-select
    FOR UPDATE on the cutoff predicate skips a revived row, so the sweep can
    never destroy a live secret + all its history or publish a bogus ``purged``
    event for a secret that is back in service."""
    db = get_db()
    async with db.transaction():
        live = (
            await Secret.objects.filter(id=secret.id, deleted_at__lt=cutoff)
            .select_for_update()
            .first()
        )
        if live is None:
            return False
        await SecretVersion.objects.filter(secret_id=live.id).delete()
        await Secret.objects.filter(id=live.id).delete()
        if namespace:
            await _enqueue_outbox(
                namespace, live.key, "purged", {"version": live.current_version}
            )
    return True


async def retention_sweep(cutoff: datetime | None = None) -> None:
    """Purge soft-deleted secrets past the retention window.

    A hard purge is an access too: it publishes a ``purged`` change event (so
    subscribers learn the secret is truly gone) and writes a system audit row,
    matching the fidelity of the admin-triggered purge path. ``cutoff`` defaults
    to the configured window; it is a parameter so a test can drive the sweep
    with a controlled boundary."""
    if cutoff is None:
        cutoff = utc_now() - timedelta(days=_config.retention_days)
    expired = await Secret.objects.filter(deleted_at__lt=cutoff).all()
    if not expired:
        return
    ns_names = {ns.id: ns.name for ns in await Namespace.objects.all()}
    for secret in expired:
        namespace = ns_names.get(secret.namespace_id, "")
        # The re-select under lock skips a secret revived since the snapshot; the
        # metric/audit/log fire only when a purge actually happened.
        if not await _purge_if_still_expired(secret, namespace, cutoff):
            continue
        if namespace:
            NAMESPACE_ACCESS.inc_tuple((namespace, "ok"))
        await _access.record(
            None,
            action="purge",
            outcome="ok",
            identity="system",
            auth_method="system",
            namespace=namespace,
            key=secret.key,
            version=secret.current_version,
        )
        logger.info(
            "Retention purge: secret id={sid} after {d}d soft-delete",
            sid=secret.id,
            d=_config.retention_days,
        )


async def audit_retention_sweep() -> None:
    """Trim audit rows past the audit-retention window so the append-only
    access log stays bounded (self-managing, like the secret-retention sweep).
    The platform's batched delete bounds each statement's row locks over the
    indexed ``created_at``; the window is this service's configuration."""
    cutoff = utc_now() - timedelta(days=_config.audit_retention_days)
    deleted = await retention.purge(AccessLog, before=cutoff)
    if deleted:
        logger.info(
            "Audit retention: trimmed {n} rows older than {d}d",
            n=deleted,
            d=_config.audit_retention_days,
        )


async def _notify_if_still_due(secret, namespace: str, now: datetime) -> bool:
    """Emit the ``expired`` event for one due secret inside a transaction, but
    only if it STILL matches the snapshot predicate (un-notified AND past-due)
    under a conditional update. Returns True iff the event fired.

    A concurrent ``put_secret`` between the sweep's snapshot and here writes a
    new version, clears ``expiry_notified``, and re-arms ``rotation_due`` to a
    FUTURE date. The conditional update then matches nothing, so the sweep
    neither suppresses that new deadline (leaving the row armed for the future)
    nor publishes a stale-version ``expired`` event."""
    db = get_db()
    async with db.transaction():
        armed = await Secret.objects.filter(
            id=secret.id, expiry_notified=False, rotation_due__lte=now
        ).update(expiry_notified=True)
        if armed and namespace:
            await _enqueue_outbox(
                namespace,
                secret.key,
                "expired",
                {
                    "version": secret.current_version,
                    "rotation_due": secret.rotation_due.isoformat()
                    if secret.rotation_due
                    else "",
                },
            )
    return bool(armed)


async def rotation_due_sweep() -> None:
    """Publish an ``expired`` change event once per secret whose declared
    ``rotation_due`` has passed — subscribers treat it as a prompt to rotate.
    The secret keeps serving (expiry is advisory). Queries the indexed
    rotation_due/expiry_notified columns, so it touches only the due,
    not-yet-notified rows rather than scanning every secret."""
    now = utc_now()
    due_secrets = await Secret.objects.filter(
        deleted_at=None, expiry_notified=False, rotation_due__lte=now
    ).all()
    if not due_secrets:
        return
    ns_names = {ns.id: ns.name for ns in await Namespace.objects.all()}
    for secret in due_secrets:
        namespace = ns_names.get(secret.namespace_id, "")
        if await _notify_if_still_due(secret, namespace, now):
            logger.info(
                "Rotation due: {ns}/{key} (due {d})",
                ns=namespace,
                key=secret.key,
                d=secret.rotation_due,
            )


#: The secret-retention, rotation-due and audit-retention sweeps: schedules on
#: this job queue, each a row in jorb_schedule fired once per tick across every
#: server process (readiness under the queue's name and its halves,
#: ``hypersecret.maintenance.workers`` / ``.housekeeping``, so a housekeeping
#: thread that stopped -- no sweep ever fires again -- and workers that died
#: -- fired sweeps never run -- read apart). A schedule runs at
#: most one job at a time, so a slow pass never stacks behind itself. Each
#: interval is any positive number of seconds (an interval schedule, ticking
#: on the epoch's grid): the demo's five-second rotation sweep as much as the
#: hourly default.
_maintenance = JobQueue(app.db, name="hypersecret.maintenance", workers=1)
_maintenance.schedule(
    retention_sweep,
    every_seconds=_config.retention_sweep_interval_seconds,
    name="hypersecret.retention_sweep",
)
_maintenance.schedule(
    rotation_due_sweep,
    every_seconds=_config.rotation_sweep_interval_seconds,
    name="hypersecret.rotation_due_sweep",
)
_maintenance.schedule(
    audit_retention_sweep,
    every_seconds=_config.audit_sweep_interval_seconds,
    name="hypersecret.audit_retention_sweep",
)
_maintenance.install(app)

# One-liner mTLS adoption: install() registers the startup build (with the app's
# ACTUAL bound plaintext port as upstream, so a moved port can never desync the
# terminator), a ``mtls_terminator`` readiness check, and the shutdown stop —
# staying disabled when listen_port/cert_file are unset. ``_mtls.terminator`` is
# the running terminator after startup (None otherwise).
_mtls = MTLSTerminator.install(
    app,
    listen_port=_config.mtls_listen_port,
    cert_file=_config.mtls_cert_file,
    key_file=_config.mtls_key_file,
    ca_file=_config.mtls_ca_file,
    listen_host="127.0.0.1" if _DEBUG else "0.0.0.0",
    max_connections=_config.mtls_max_connections,
    idle_timeout_seconds=_config.mtls_idle_timeout_seconds,
)


# ---------------------------------------------------------------------------
# Admin panel + health + docs
# ---------------------------------------------------------------------------

admin = HyperAdmin(
    app,
    prefix="/admin",
    title="HyperSecret Admin",
    # require_setting so the admin panel's signing secret is explicitly
    # configured (≥32 chars) rather than an auto-generated per-process default
    # that would invalidate every admin session on restart. Set
    # HYPER_ADMIN_SECRET.
    secret_key=require_setting("ADMIN_SECRET", min_length=32),
)
admin.register(
    Namespace,
    list_display=["id", "name", "kek_id", "owner", "created_at"],
    search_fields=["name", "owner"],
)
admin.register(
    Secret,
    list_display=["id", "namespace_id", "key", "current_version", "deleted_at"],
    search_fields=["key"],
)
admin.register(
    SecretVersion,
    # Envelope columns are Field(exclude=True) — never shown here.
    list_display=["id", "secret_id", "version", "kek_id", "created_by", "created_at"],
    ordering="-created_at",
)
admin.register(
    ServiceIdentity,
    list_display=["id", "name", "scopes", "is_active", "key_prefix", "created_at"],
    search_fields=["name"],
)
admin.register(
    NamespaceGrant,
    list_display=[
        "id",
        "identity_id",
        "namespace_id",
        "can_read",
        "can_write",
        "granted_by",
    ],
)
admin.register(
    AccessLog,
    list_display=[
        "id",
        "created_at",
        "identity",
        "namespace",
        "key",
        "version",
        "action",
        "outcome",
    ],
    search_fields=["identity", "namespace", "key"],
    ordering="-id",
)
admin.register(
    ChangeRecord,
    # Read-only (the platform changefeed is its one writer): what has not
    # reached the hub yet, and what the hub refused (state "dead_lettered", with its
    # reason). Retry a dead-lettered record with
    # `hyper changefeed dead-letters retry` once its grant is fixed.
    list_display=[
        "id",
        "created_at",
        "subject",
        "kind",
        "state",
        "attempts",
        "last_error",
    ],
    search_fields=["subject", "state"],
    ordering="id",
)

# Readiness checks — the DB is checked by mount_health; the mTLS front door is
# registered by MTLSTerminator.install() above, and each job queue reports
# itself (hypersecret.outbound, hypersecret.maintenance) and its two halves
# (<queue>.workers, <queue>.housekeeping) through its install() -- so /ready
# fails when a worker has died rather than reporting healthy while no events
# can be published.

app.mount_health()
mount_docs(app)

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("hypersecret").port
    app.run(host="127.0.0.1", port=port)
