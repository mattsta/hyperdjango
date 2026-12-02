"""The routers this one peers with: proposal, identity, keys, lifecycle.

**Proposal.** :func:`propose_peer` fetches ``<base_url>/.well-known/irx``
(:mod:`hyperdjango.outbound`, the IRX target policy, bounded), verifies it
(:func:`~.identity.verify_identity` — its router id bound to the host it was
fetched from) and records the peer ``pending`` with its keys, under the
organization the operator names for it (its traffic to us is that
organization's). A router id or an organization already peered: 409.

**Identity and keys.** :func:`refresh_identity` fetches and verifies the
document again and folds its keys in: a new kid is recorded, a kid the
document lists revoked — or no longer lists at all — is marked revoked
(never unmarked: dropping a key is withdrawing it), and a kid the document
binds to another key than the one recorded is refused (``key_changed`` — a
substituted key is an attack, not a rotation). The job refreshes every peer
whose document is older than :data:`IDENTITY_MAX_AGE`, and every remote
router an active import was signed by (:func:`refresh_due`).
:func:`verify_from_peer` verifies a peer's token against the keys recorded;
an unknown kid, or a signature that does not verify, refetches the document
once — at most every :data:`KEY_REFETCH` per peer, measured from the last
ATTEMPT, which one caller claims atomically (:func:`refetch_once`), so a
flood of tokens under unknown kids makes at most one fetch — and tries
again; a refetch that is paused or fails leaves the ORIGINAL refusal
(:class:`~hyperdjango.jws.JwsRefused`), never another exception. An ended
peer's recorded keys verify nothing.
:func:`router_keys` answers any router on an imported ad's path: an active
(or pending/suspended) peer's recorded keys, or any other router's from its
OWN identity document (fetched over ``https`` on the default port — ``http``
and a named port only where ``IRX_ALLOW_HTTP`` allows them — and kept as a
:class:`~services.marketplace.models.RemoteRouter` until
:data:`IDENTITY_MAX_AGE`; a failed fetch is remembered and not tried again
for :data:`KEY_REFETCH`; a caller passes a :class:`FetchBudget`, so one
pull fetches at most ``IRX_REMOTE_FETCH_BUDGET`` remote identities), never
keys a transit vouches for.

**Lifecycle.** ``pending → active`` (:func:`activate_peer`: its identity
verified; a bilateral peering names the agreement both operators signed),
``active ⇄ suspended`` (:func:`suspend_peer` / :func:`resume_peer`), and
``ended`` from any (:func:`end_peer`, terminal). Every verb takes the
peer's lock, writes its row and its activity entry in one transaction.
"""

import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from hyperdjango.audit import Actor, ActorVia, EntityRef, record_activity
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Q
from hyperdjango.jws import Ed25519Key, JwsRefusal, JwsRefused, VerifiedJws, verify
from hyperdjango.locks import locked_key
from hyperdjango.orgs import Organization
from hyperdjango.outbound import OutboundFailed, request
from hyperdjango.telemetry.metrics import CounterVec, GaugeVec
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.contracts import ContractSpec, sign_contract
from services.marketplace.federation.identity import (
    ALLOW_HTTP,
    FETCH_TIMEOUT_MS,
    IDENTITY_MAX_BYTES,
    IDENTITY_PATH,
    IdentityRefused,
    VerifiedIdentity,
    origin_of,
    target_policy,
    verify_identity,
)
from services.marketplace.models import (
    ContractKind,
    ImportedAd,
    ImportState,
    PeerKey,
    PeerRouter,
    PeerState,
    PeerTier,
    Provider,
    ProviderKind,
    RemoteRouter,
)

_THIS = sys.modules[__name__]

IRX_PEERS = GaugeVec(
    "hyperdjango_marketplace_irx_peers",
    "Peer routers, by state (set by the identity refresh job)",
    ["state"],
)

IRX_NS = "irx_peer"
"""The lock namespace of one peer's row."""

PERM_MANAGE_PEERS = "irx.manage"
"""The operator's permission over peers (a platform permission)."""

REASON_MAX = 200

KEY_REFETCH_SECONDS = "IRX_KEY_REFETCH_SECONDS"
IDENTITY_MAX_AGE_SECONDS = "IRX_IDENTITY_MAX_AGE_SECONDS"
REMOTE_FETCH_BUDGET = "IRX_REMOTE_FETCH_BUDGET"
FAILURE_MAX = 200

register_setting(
    SettingDefinition(
        name=REMOTE_FETCH_BUDGET,
        type=int,
        default=8,
        min_value=1,
        max_value=256,
        description="how many remote routers' identities one pull of one peer "
        "may fetch (a transit naming more signers than this is refused)",
    )
)

register_setting(
    SettingDefinition(
        name=KEY_REFETCH_SECONDS,
        type=int,
        default=60,
        min_value=1,
        max_value=86_400,
        description="the least time between two fetches of one peer's identity "
        "on an unknown kid or a failed verification",
    )
)
register_setting(
    SettingDefinition(
        name=IDENTITY_MAX_AGE_SECONDS,
        type=int,
        default=3600,
        min_value=60,
        max_value=86_400,
        description="how old a peer's identity document may grow before the job "
        "fetches it again",
    )
)

IRX_IDENTITY_FETCHES = CounterVec(
    "hyperdjango_marketplace_irx_identity_fetches_total",
    "Peer identity documents fetched, by result (verified, refused: it did not "
    "verify, failed: no whole answer)",
    ["result"],
)


IRX_KEY_REFETCHES = CounterVec(
    "hyperdjango_marketplace_irx_key_refetches_total",
    "Identity refetches asked for by a token under an unknown or failing key, "
    "or by a chain signer, by kind (peer, remote) and result (refreshed, "
    "paused: tried too recently, failed, budget: the pull's fetches spent)",
    ["kind", "result"],
)


@dataclass(slots=True)
class FetchBudget:
    """How many remote routers' identities a caller (one pull of one peer)
    may still fetch — :func:`router_keys` spends one per fetch."""

    left: int

    @classmethod
    def from_settings(cls) -> FetchBudget:
        return cls(int(get_setting(REMOTE_FETCH_BUDGET)))


class PeerRefused(ValueError):
    """A peer verb that cannot be done as stated (400)."""


class PeerConflict(ValueError):
    """A peer verb refused by the peer's state (409)."""


class PeerNotFound(LookupError):
    """No such peer (404)."""


register_exception_status(PeerRefused, 400, safe_detail=True)
register_exception_status(IdentityRefused, 400, safe_detail=True)
register_exception_status(PeerConflict, 409, safe_detail=True)
register_exception_status(PeerNotFound, 404, safe_detail=True)


def _reason(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise PeerRefused("a peer verb states its reason")
    return cleaned[:REASON_MAX]


async def _audit(
    verb: str, peer_id: int, by: int | None, detail: dict[str, JSONValue]
) -> None:
    await record_activity(
        f"irx.{verb}",
        EntityRef("irx_peer", peer_id),
        actor=None if by is None else Actor(id=by, via=ActorVia.SESSION),
        detail=detail,
    )


# ── Identity ─────────────────────────────────────────────────────────────────


async def fetch_identity(base_url: str, at: datetime) -> VerifiedIdentity:
    """``base_url``'s identity document, fetched and verified (module
    docstring). Refused by name: :class:`IdentityRefused`."""
    scheme, host = origin_of(base_url)
    try:
        answer = await request(
            "GET",
            f"{scheme}://{host}{IDENTITY_PATH}",
            policy=target_policy(),
            max_bytes=int(get_setting(IDENTITY_MAX_BYTES)),
            timeout_seconds=int(get_setting(FETCH_TIMEOUT_MS)) / 1000,
            headers=(("Accept", "application/json"),),
        )
    except OutboundFailed as exc:
        IRX_IDENTITY_FETCHES.inc_tuple(("failed",))
        raise IdentityRefused(f"identity of {host}: {exc}") from None
    if answer.status != 200:
        IRX_IDENTITY_FETCHES.inc_tuple(("failed",))
        raise IdentityRefused(f"identity of {host}: answered {answer.status}")
    try:
        found = verify_identity(answer.body, host=host, at=at, scheme=scheme)
    except IdentityRefused:
        IRX_IDENTITY_FETCHES.inc_tuple(("refused",))
        raise
    IRX_IDENTITY_FETCHES.inc_tuple(("verified",))
    return found


async def _fold_keys(
    peer: PeerRouter, identity: VerifiedIdentity, at: datetime, db: Database
) -> None:
    """``identity``'s keys into ``peer``'s: new kids recorded, revoked ones
    marked; a recorded kid bound to another key refused."""
    held = {
        k.kid: k for k in await PeerKey.objects.using(db).filter(peer_id=peer.id).all()
    }
    keys = authority_objects(PeerKey, _THIS).using(db)
    fresh: list[PeerKey] = []
    for key in identity.keys:
        jwk = key.jwk()
        known = held.get(key.kid)
        if known is None:
            fresh.append(
                PeerKey(
                    peer_id=peer.id,
                    kid=key.kid,
                    public_jwk=jwk,
                    not_before=key.not_before,
                    expires_at=key.expires,
                    revoked_at=at if key.kid in identity.revoked else None,
                )
            )
        elif known.public_jwk.get("x") != jwk["x"]:
            raise IdentityRefused(
                f"identity of {peer.router_id}: key_changed — kid {key.kid!r} "
                "is bound to another key than the one recorded"
            )
    if fresh:
        await keys.bulk_create(fresh)
    published = {key.kid for key in identity.keys}
    newly = sorted(
        kid
        for kid, known in held.items()
        if known.revoked_at is None
        and (kid in identity.revoked or kid not in published)
    )
    if newly:
        await keys.filter(peer_id=peer.id, kid__in=newly).update(revoked_at=at)


async def _now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def _locked(peer_id: int, db: Database) -> PeerRouter:
    await locked_key(db, IRX_NS, peer_id)
    peer = await PeerRouter.objects.using(db).filter(id=peer_id).first()
    if peer is None:
        raise PeerNotFound(f"peer {peer_id} does not exist")
    return peer


async def refresh_identity(peer_id: int, db: Database) -> PeerRouter:
    """Fetch ``peer_id``'s identity again and fold its keys in (module
    docstring). A document that does not verify changes nothing."""
    peer = await PeerRouter.objects.using(db).filter(id=peer_id).first()
    if peer is None:
        raise PeerNotFound(f"peer {peer_id} does not exist")
    rows = authority_objects(PeerRouter, _THIS).using(db).filter(id=peer_id)
    try:
        identity = await fetch_identity(peer.base_url, await _now(db))
        if identity.router_id != peer.router_id:
            raise IdentityRefused(
                f"identity: router id changed from {peer.router_id!r}"
            )
        async with db.transaction():
            peer = await _locked(peer_id, db)
            at = await _now(db)
            await _fold_keys(peer, identity, at, db)
            await rows.update(
                identity_doc=identity.document,
                identity_fetched_at=at,
                identity_attempted_at=at,
                identity_failure="",
            )
    except IdentityRefused as exc:
        await rows.update(
            identity_attempted_at=await _now(db),
            identity_failure=str(exc)[:FAILURE_MAX],
        )
        raise
    return await PeerRouter.objects.using(db).filter(id=peer_id).first()


async def refetch_once(peer_id: int, db: Database) -> str:
    """Fetch ``peer_id``'s identity again because a token did not verify —
    unless one was tried within :data:`KEY_REFETCH` (from any caller: the
    attempt is claimed with one conditional update, so concurrent callers
    make one fetch). ``""`` when the keys were refreshed, else why not."""
    at = await _now(db)
    pause = timedelta(seconds=int(get_setting(KEY_REFETCH_SECONDS)))
    claimed = await (
        authority_objects(PeerRouter, _THIS)
        .using(db)
        .filter(id=peer_id)
        .filter(
            Q(identity_attempted_at__isnull=True)
            | Q(identity_attempted_at__lt=at - pause)
        )
        .exclude(state=PeerState.ENDED)
        .update(identity_attempted_at=at)
    )
    if not claimed:
        IRX_KEY_REFETCHES.inc_tuple(("peer", "paused"))
        return "its identity was tried too recently to fetch again"
    try:
        await refresh_identity(peer_id, db)
    except IdentityRefused as exc:
        IRX_KEY_REFETCHES.inc_tuple(("peer", "failed"))
        return f"its identity refetch failed: {exc}"
    IRX_KEY_REFETCHES.inc_tuple(("peer", "refreshed"))
    return ""


async def refresh_due(db: Database) -> int:
    """Refresh every live peer whose identity is older than the setting's
    age (the job's). How many were refreshed; one that fails is left for the
    next run (its keys stay those last verified, until they expire)."""
    now = await _now(db)
    oldest = now - timedelta(seconds=int(get_setting(IDENTITY_MAX_AGE_SECONDS)))
    due = (
        await PeerRouter.objects.using(db)
        .filter(state__in=[PeerState.PENDING, PeerState.ACTIVE, PeerState.SUSPENDED])
        .filter(identity_fetched_at__lt=oldest)
        .order_by("id")
        .values_list("id", flat=True)
        .all()
    )
    done = 0
    for peer_id in due:
        try:
            await refresh_identity(peer_id, db)
        except IdentityRefused:
            continue
        done += 1
    done += await _refresh_remote_signers(now, oldest, db)
    for state in PeerState:
        IRX_PEERS.set_tuple(
            (state.value,),
            await PeerRouter.objects.using(db).filter(state=state).count(),
        )
    return done


async def _refresh_remote_signers(now: datetime, oldest: datetime, db: Database) -> int:
    """Fetch again every remote router an active import was signed by whose
    identity is older than ``oldest`` — so a key it revokes, or stops
    publishing, withdraws what it signed here. How many were refreshed."""
    signers = {
        signer["router"]
        for signed in await ImportedAd.objects.using(db)
        .filter(state=ImportState.ACTIVE)
        .values_list("signers", flat=True)
        .all()
        for signer in signed
    }
    peered = set(
        await PeerRouter.objects.using(db)
        .exclude(state=PeerState.ENDED)
        .values_list("router_id", flat=True)
        .all()
    )
    done = 0
    for router_id in sorted(signers - peered):
        held = await RemoteRouter.objects.using(db).filter(router_id=router_id).first()
        if (
            held is not None
            and held.fetched_at is not None
            and held.fetched_at >= oldest
        ):
            continue
        try:
            await _fetch_remote(router_id, now, db)
        except IdentityRefused:
            continue
        done += 1
    return done


async def peer_keys(peer_id: int, db: Database) -> dict[str, Ed25519Key]:
    """``peer_id``'s recorded keys that are not revoked, by kid — none for an
    ended peer (its identity is no longer refreshed, so nothing it signs is
    taken on the keys last seen)."""
    if (
        not await PeerRouter.objects.using(db)
        .filter(id=peer_id)
        .exclude(state=PeerState.ENDED)
        .exists()
    ):
        return {}
    return {
        k.kid: Ed25519Key.from_jwk(k.public_jwk)
        for k in await PeerKey.objects.using(db)
        .filter(peer_id=peer_id, revoked_at__isnull=True)
        .all()
    }


async def verify_from_peer(
    token: str,
    peer_id: int,
    db: Database,
    *,
    payload: bytes | None = None,
    understood: frozenset[str] = frozenset(),
) -> VerifiedJws:
    """``token`` verified against ``peer_id``'s keys; on an unknown kid or a
    failed verification the identity is fetched again once (at most every
    ``IRX_KEY_REFETCH_SECONDS``) and the token tried again."""
    at = await _now(db)
    try:
        return verify(
            token,
            (await peer_keys(peer_id, db)).get,
            at=at,
            payload=payload,
            understood=understood,
        )
    except JwsRefused as exc:
        if exc.reason not in (JwsRefusal.UNKNOWN_KEY, JwsRefusal.SIGNATURE):
            raise
        if not await PeerRouter.objects.using(db).filter(id=peer_id).exists():
            raise PeerNotFound(f"peer {peer_id} does not exist") from None
        why = await refetch_once(peer_id, db)
        if why:
            raise JwsRefused(exc.reason, f"{exc} ({why})") from None
    return verify(
        token,
        (await peer_keys(peer_id, db)).get,
        at=await _now(db),
        payload=payload,
        understood=understood,
    )


def _remote_base(router_id: str) -> str:
    """The base URL a remote router's identity is fetched from — ``https``
    on the default port; ``http`` and a named port only where
    ``IRX_ALLOW_HTTP`` allows them (a transit may name any router, so a
    named port would let it aim our fetches at any service on a public
    host)."""
    host = router_id.removeprefix("irx:")
    if host == router_id or not host:
        raise IdentityRefused(f"{router_id[:60]!r} is not an irx router id")
    development = bool(get_setting(ALLOW_HTTP))
    base = f"{'http' if development else 'https'}://{host}"
    try:
        port = urlsplit(base).port
    except ValueError:
        raise IdentityRefused(f"{router_id[:60]!r}: not a host") from None
    if port is not None and not development:
        raise IdentityRefused(f"{router_id[:60]!r}: a router on a named port")
    origin_of(base)
    return base


async def _upsert_remote(
    router_id: str, values: dict[str, JSONValue | datetime | None], db: Database
) -> None:
    async with db.transaction():
        await locked_key(db, "irx_remote_router", router_id)
        rows = authority_objects(RemoteRouter, _THIS).using(db)
        held = await RemoteRouter.objects.using(db).filter(router_id=router_id).first()
        if held is None:
            await rows.bulk_create([RemoteRouter(router_id=router_id, **values)])
        else:
            await rows.filter(id=held.id).update(**values)


async def _fetch_remote(router_id: str, at: datetime, db: Database) -> RemoteRouter:
    """``router_id``'s identity fetched from its own host and kept — or the
    failure kept and :class:`IdentityRefused`."""
    try:
        base = _remote_base(router_id)
        identity = await fetch_identity(base, at)
        if identity.router_id != router_id:
            raise IdentityRefused(
                f"identity of {router_id[:60]} names {identity.router_id[:60]}"
            )
    except IdentityRefused as exc:
        IRX_KEY_REFETCHES.inc_tuple(("remote", "failed"))
        await _upsert_remote(
            router_id, {"attempted_at": at, "failure": str(exc)[:FAILURE_MAX]}, db
        )
        raise
    IRX_KEY_REFETCHES.inc_tuple(("remote", "refreshed"))
    await _upsert_remote(
        router_id,
        {
            "public_jwks": [
                k.jwk() for k in identity.keys if k.kid not in identity.revoked
            ],
            "fetched_at": at,
            "attempted_at": at,
            "failure": "",
        },
        db,
    )
    return await RemoteRouter.objects.using(db).filter(router_id=router_id).first()


async def router_keys(
    router_id: str, db: Database, budget: FetchBudget
) -> dict[str, Ed25519Key]:
    """``router_id``'s verifying keys by kid (module docstring) — refused
    (:class:`IdentityRefused`) when it names no host, its identity cannot be
    fetched and verified (or failed within :data:`KEY_REFETCH`), or
    ``budget`` is spent."""
    peer = await PeerRouter.objects.using(db).filter(router_id=router_id).first()
    if peer is not None and peer.state is not PeerState.ENDED:
        return await peer_keys(peer.id, db)
    at = await _now(db)
    oldest = at - timedelta(seconds=int(get_setting(IDENTITY_MAX_AGE_SECONDS)))
    pause = timedelta(seconds=int(get_setting(KEY_REFETCH_SECONDS)))
    held = await RemoteRouter.objects.using(db).filter(router_id=router_id).first()
    if held is None or held.fetched_at is None or held.fetched_at < oldest:
        if held is not None and held.failure and at - held.attempted_at < pause:
            IRX_KEY_REFETCHES.inc_tuple(("remote", "paused"))
            raise IdentityRefused(f"{router_id[:60]}: {held.failure}")
        if budget.left <= 0:
            IRX_KEY_REFETCHES.inc_tuple(("remote", "budget"))
            raise IdentityRefused(
                f"{router_id[:60]}: this pull's remote identity fetches are spent"
            )
        budget.left -= 1
        held = await _fetch_remote(router_id, at, db)
    keys = (Ed25519Key.from_jwk(doc) for doc in held.public_jwks)
    return {k.kid: k for k in keys}


# ── Lifecycle ────────────────────────────────────────────────────────────────


async def propose_peer(
    base_url: str,
    tier: PeerTier,
    org_id: int,
    reason: str,
    *,
    by: int | None,
    db: Database,
) -> PeerRouter:
    """Record the router at ``base_url`` as a pending peer, its identity
    verified (module docstring)."""
    why = _reason(reason)
    scheme, host = origin_of(base_url)
    origin = f"{scheme}://{host}"
    if await Organization.objects.using(db).filter(id=org_id).first() is None:
        raise PeerRefused(f"organization {org_id} does not exist")
    identity = await fetch_identity(origin, await _now(db))
    async with db.transaction():
        await locked_key(db, IRX_NS, "propose")
        if (
            await PeerRouter.objects.using(db)
            .filter(router_id=identity.router_id)
            .exists()
        ):
            raise PeerConflict(f"{identity.router_id} is already a peer")
        if await PeerRouter.objects.using(db).filter(org_id=org_id).exists():
            raise PeerConflict(f"organization {org_id} is already a peer's")
        at = await _now(db)
        (peer,) = await (
            authority_objects(PeerRouter, _THIS)
            .using(db)
            .bulk_create(
                [
                    PeerRouter(
                        router_id=identity.router_id,
                        base_url=origin,
                        tier=tier,
                        org_id=org_id,
                        identity_doc=identity.document,
                        identity_fetched_at=at,
                    )
                ]
            )
        )
        await _fold_keys(peer, identity, at, db)
        await _audit(
            "propose",
            peer.id,
            by,
            {
                "router_id": peer.router_id,
                "tier": tier.value,
                "org_id": org_id,
                "reason": why,
            },
        )
    return peer


@dataclass(frozen=True, slots=True)
class _Move:
    verb: str
    allowed: frozenset[PeerState]
    to: PeerState


_ACTIVATE = _Move("activate", frozenset({PeerState.PENDING}), PeerState.ACTIVE)
_SUSPEND = _Move("suspend", frozenset({PeerState.ACTIVE}), PeerState.SUSPENDED)
_RESUME = _Move("resume", frozenset({PeerState.SUSPENDED}), PeerState.ACTIVE)
_END = _Move(
    "end",
    frozenset({PeerState.PENDING, PeerState.ACTIVE, PeerState.SUSPENDED}),
    PeerState.ENDED,
)


async def _move(
    peer_id: int,
    move: _Move,
    reason: str,
    *,
    by: int | None,
    db: Database,
    agreement_ref: str | None = None,
) -> PeerRouter:
    why = _reason(reason)
    async with db.transaction():
        peer = await _locked(peer_id, db)
        if peer.state not in move.allowed:
            raise PeerConflict(
                f"peer {peer_id} is {peer.state.value}; {move.verb} moves "
                f"{', '.join(sorted(s.value for s in move.allowed))}"
            )
        values: dict[str, JSONValue | PeerState] = {
            "state": move.to,
            "state_reason": why,
        }
        if agreement_ref is not None:
            values["agreement_ref"] = agreement_ref
        await (
            authority_objects(PeerRouter, _THIS)
            .using(db)
            .filter(id=peer_id)
            .update(**values)
        )
        detail: dict[str, JSONValue] = {"from": peer.state.value, "reason": why}
        if agreement_ref:
            detail["agreement_ref"] = agreement_ref
        await _audit(move.verb, peer_id, by, detail)
    return await PeerRouter.objects.using(db).filter(id=peer_id).first()


async def activate_peer(
    peer_id: int,
    reason: str,
    *,
    agreement_ref: str = "",
    by: int | None,
    db: Database,
) -> PeerRouter:
    """``pending → active``: its identity verified, and — bilateral — the
    reference of the agreement both operators signed."""
    peer = await PeerRouter.objects.using(db).filter(id=peer_id).first()
    if peer is None:
        raise PeerNotFound(f"peer {peer_id} does not exist")
    if peer.identity_fetched_at is None:
        raise PeerConflict(f"peer {peer_id}'s identity has not been verified")
    ref = agreement_ref.strip()[:REASON_MAX]
    if peer.tier is PeerTier.BILATERAL and not ref:
        raise PeerRefused(
            "a bilateral peering is activated under the agreement both operators "
            "signed: name it (agreement_ref)"
        )
    return await _move(peer_id, _ACTIVATE, reason, by=by, db=db, agreement_ref=ref)


async def suspend_peer(
    peer_id: int, reason: str, *, by: int | None, db: Database
) -> PeerRouter:
    """``active → suspended``."""
    return await _move(peer_id, _SUSPEND, reason, by=by, db=db)


async def resume_peer(
    peer_id: int, reason: str, *, by: int | None, db: Database
) -> PeerRouter:
    """``suspended → active``."""
    return await _move(peer_id, _RESUME, reason, by=by, db=db)


async def end_peer(
    peer_id: int, reason: str, *, by: int | None, db: Database
) -> PeerRouter:
    """Any live state ``→ ended`` (terminal)."""
    return await _move(peer_id, _END, reason, by=by, db=db)


# ── Import ───────────────────────────────────────────────────────────────────


KEY_MAX = 512


def _provider_slug(router_id: str) -> str:
    host = router_id.removeprefix("irx:")
    cleaned = "".join(c if c.isalnum() else "-" for c in host.lower()).strip("-")
    return f"irx-{cleaned}"[:100]


async def enable_import(
    peer_id: int,
    markup_bps: int,
    import_key: str,
    reason: str,
    *,
    by: int | None,
    db: Database,
) -> PeerRouter:
    """Import ``peer_id``'s catalog from now: the peer becomes a provider
    here (``kind=peer``, its organization's, made once) under a spread
    contract (the peer is owed its advertised prices; the customer pays
    them times ``1 + markup_bps/10⁴``), and the key the peer issued us is
    kept, encrypted, to read its feed. The peer must be active. Setting it
    again changes the markup and the key (the provider and its contract
    stay)."""
    why = _reason(reason)
    if not 0 <= markup_bps <= 10_000:
        raise PeerRefused("markup_bps is 0 to 10000")
    key = import_key.strip()
    if len(key) > KEY_MAX or any(c.isspace() for c in key):
        raise PeerRefused(f"import_key: at most {KEY_MAX} characters, no spaces")
    async with db.transaction():
        peer = await _locked(peer_id, db)
        if peer.state is not PeerState.ACTIVE:
            raise PeerConflict(
                f"peer {peer_id} is {peer.state.value}; import needs it active"
            )
        provider_id = peer.provider_id
        if provider_id is None:
            provider = Provider(
                org_id=peer.org_id,
                slug=_provider_slug(peer.router_id),
                display_name=str(peer.identity_doc.get("name") or peer.router_id)[:200],
                kind=ProviderKind.PEER,
            )
            await provider.save(db=db)
            provider_id = provider.id
            await sign_contract(
                ContractSpec(
                    kind=ContractKind.PROVIDER, take_bps=None, provider_id=provider_id
                ),
                by=by,
                db=db,
            )
        await (
            authority_objects(PeerRouter, _THIS)
            .using(db)
            .filter(id=peer_id)
            .update(
                provider_id=provider_id, import_markup_bps=markup_bps, import_key=key
            )
        )
        await _audit(
            "enable_import",
            peer_id,
            by,
            {"provider_id": provider_id, "markup_bps": markup_bps, "reason": why},
        )
    return await PeerRouter.objects.using(db).filter(id=peer_id).first()


def peer_json(peer: PeerRouter) -> dict[str, JSONValue]:
    """A peer as the operator reads it."""
    return {
        "id": peer.id,
        "router_id": peer.router_id,
        "base_url": peer.base_url,
        "tier": peer.tier.value,
        "org_id": peer.org_id,
        "state": peer.state.value,
        "state_reason": peer.state_reason,
        "agreement_ref": peer.agreement_ref,
        "identity_fetched_at": None
        if peer.identity_fetched_at is None
        else peer.identity_fetched_at.isoformat(),
        "name": peer.identity_doc.get("name", ""),
        "provider_id": peer.provider_id,
        "import_markup_bps": peer.import_markup_bps,
        "importing": peer.provider_id is not None,
    }
