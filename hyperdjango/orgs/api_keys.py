"""Organization-owned API keys: the machine caller's way into an organization.

``SignedAPIKeyMixin`` already answers "is this key real and still valid" without
a database hit for a forgery. What it does not answer is "who is this key acting
as" — ownership is whatever the application bolted on. :class:`OrgAPIKeyMixin`
supplies that answer once: a key belongs to an organization, records the member
who created it, and carries scopes; :class:`OrgAPIKeyAuth` turns a verified key
into the request's :class:`~hyperdjango.orgs.principal.OrgPrincipal`.

That principal is the ONE answer to "who is this caller". It is attached as
``request.api_principal`` and, when nothing else identified the caller, as
``request.user``, and every reader downstream — the guard requirements, the
REST authentication and permission classes, the metering account resolver, the
rate-limit key functions, the organization resolver — reads it rather than
looking at the key header again. A request this middleware accepted is
therefore authenticated to all of them, and a request it refused never reaches
any of them.

The middleware deliberately does NOT establish the tenant context. It states
who the caller is; the organization resolver reads ``request.api_principal``
and decides what the request is scoped to. One authority per question.

Ordering: ``OrgAPIKeyAuth`` must run BEFORE ``TenantMiddleware``, because the
resolver behind ``TenantMiddleware`` reads the principal this middleware sets.
Installed after the application's ``SessionAuth`` so a session-authenticated
request is unaffected — a request with no key passes straight through.

A key's authority is its CREATOR'S, as it stands now, narrowed by its scopes.
On the verification miss that already reads the creator's roles, the
middleware also reads the creator's membership and their permissions inside the
organization (:class:`_CreatorAuthority`), cached with the roles and dropped
with them by every RBAC change, suspension, removal and revocation. A key whose
creator is no longer an ACTIVE member — suspended, removed, or whose account was
deleted (which nulls ``created_by_user_id``; ``org_owned`` tells that apart from
a key the organization itself was issued) — is refused. A hit costs one
attribute read more than it did.

A machine client calls with the same key over and over, so ``OrgAPIKeyAuth``
memoizes both halves of verification for ``ORG_API_KEY_CACHE_TTL_SECONDS`` seconds —
the stored hash a raw key names, and what the key behind that hash authorizes —
and a repeat call becomes a request with no query and no signature arithmetic.
The signature pre-check still runs for a key neither map has seen, so a forgery
reaches no database and leaves no entry in either map, and expiry is re-read
from the entry on every request. Revocation inside this
process — ``revoke_for_member``, :meth:`OrgAPIKeyMixin.deactivate`,
``OrgService.set_org_active``, or :meth:`OrgAPIKeyAuth.invalidate` by hand —
drops the affected entries at once; a revocation performed by a different
process is bounded by the TTL instead.

Usage:
    from hyperdjango.orgs import OrgAPIKeyAuth, OrgAPIKeyMixin
    from hyperdjango.signing import api_key_signing_keys

    class OrgAPIKey(OrgAPIKeyMixin, TimestampMixin, Model):
        class Meta:
            table = "app_org_api_keys"

        class TokenConfig:
            keys = api_key_signing_keys("app_org_api_keys")
            key_display_prefix = "sk_acme_"

    await create_table_for_model(OrgAPIKey)
    app.use(OrgAPIKeyAuth(model=OrgAPIKey))      # before TenantMiddleware
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar

from hyperdjango.auth.key_auth import (
    FRONT_SLOT,
    INVALID_KEY_DETAIL,
    KEY_CACHE_MAX_ENTRIES,
    TOUCH_INTERVAL_SECONDS,
    Admission,
    DisabledCache,
    SignedKeyAuth,
    extract_key,
    live_middlewares,
    notify_revocation,
    own_int,
    own_names,
    own_str,
    touch_anchor,
    touch_last_used,
)
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import GroupPermission, PrincipalVia, User
from hyperdjango.clock import utc_now
from hyperdjango.conf import SETTING_DEFINITIONS, get_setting
from hyperdjango.database import get_db
from hyperdjango.expressions import Q
from hyperdjango.identity import parse_scopes
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.models import Field, Index
from hyperdjango.orgs.lifecycle import in_service
from hyperdjango.orgs.models import (
    ORG_BLOB_COLUMNS,
    Membership,
    MembershipState,
    Organization,
)
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.orgs.roles import org_role_set, role_group_name
from hyperdjango.orgs.session import _dual_forms
from hyperdjango.orgs.signals import api_key_revoked
from hyperdjango.signing import SignedAPIKeyMixin
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenantref import TenantKey, TenantKind
from hyperdjango.ttlcache import TTLCache

# The shared machinery's names, under the spellings this module has always
# answered to: the middleware below is that machinery specialised, and the
# tests and tools that read these reach them here.
_FRONT_SLOT = FRONT_SLOT
_KEY_CACHE_MAX_ENTRIES = KEY_CACHE_MAX_ENTRIES
_TOUCH_INTERVAL_SECONDS = TOUCH_INTERVAL_SECONDS
_DisabledCache = DisabledCache
_live_middlewares = live_middlewares

# The legal range for the verified-key cache lifetime, read from the setting's
# own definition so the bound an operator is told about and the bound the
# middleware enforces cannot drift apart.
_CACHE_TTL_SETTING = "ORG_API_KEY_CACHE_TTL_SECONDS"
_CACHE_TTL_MIN = float(SETTING_DEFINITIONS[_CACHE_TTL_SETTING].min_value)
_CACHE_TTL_MAX = float(SETTING_DEFINITIONS[_CACHE_TTL_SETTING].max_value)


_api_key_auth_total = _tel_metrics.CounterVec(
    "hyperdjango_org_api_key_auth_total",
    "Organization API-key authentication outcomes by result. 'forged' counts "
    "keys rejected by signature before any query, which is the only signal a "
    "credential sweep leaves",
    label_names=("result",),
)


async def _announce_revocation(
    *,
    org_id: int,
    key_id: int | None,
    key_prefix: str,
    count: int,
    reason: str,
    db=None,
) -> None:
    """Fire :data:`~hyperdjango.orgs.signals.api_key_revoked` once the
    revocation is visible.

    Through ``send_after_commit`` on the database the revocation was written
    through: inside a transaction the receivers run after its COMMIT, and a
    rollback — of the transaction, or of the savepoint the revocation was made
    in — means they never hear of a revocation that did not happen. Outside
    one the write has committed and they run now. Dispatch is robust and a
    raising receiver is logged loudly rather than propagated: the key is
    already dead, and a notification failure must not turn a successful
    revocation into an error.
    """
    await api_key_revoked.send_after_commit(
        org_id,
        db=db,
        org_id=org_id,
        key_id=key_id,
        key_prefix=key_prefix,
        count=count,
        actor_user_id=None,
        reason=reason,
    )


def _notify_revocation(
    *,
    key_hash: str | None = None,
    org_id: int | None = None,
    user_id: int | None = None,
) -> None:
    """Drop the cached verification of every organization key the arguments
    could cover, in every live :class:`OrgAPIKeyAuth`."""
    notify_revocation(OrgAPIKeyAuth, key_hash=key_hash, org_id=org_id, user_id=user_id)


@dataclass(slots=True)
class _VerifiedKey:
    """What a verified key authorizes, with nothing mutable kept past the TTL.

    Everything here is either immutable for the key's lifetime (its id, the
    organization it belongs to, who created it, its scopes, its expiry) or a
    fact the TTL and the revocation hooks bound (``org_is_active``). The key's
    ``is_active`` flag is deliberately absent: it is not cached as a value but
    encoded in the entry's existence, and revocation deletes the entry.

    ``org_slug`` and ``org_name`` are the organization's labels, read from the
    same row that answered ``org_is_active`` and bound by the same TTL. They
    are carried because the principal built from this entry is the only place
    they can reach: the middleware is where the organization row is loaded, and
    a renamed organization is shown under its old name for at most one window.

    ``last_touch`` is the monotonic time ``last_used_at`` was last known to be
    current. It is the one mutable field, and it is a single float store: a
    racing worker reads either the old or the new value and at worst writes
    ``last_used_at`` one extra time, which the row-level throttle in
    :meth:`OrgAPIKeyMixin.touch_last_used` would have allowed anyway.
    """

    key_id: int
    org_id: int
    user_id: int | None
    scopes: frozenset[str]
    expires_at: datetime | None
    org_is_active: bool
    org_slug: str
    org_name: str
    last_touch: float
    service_role: str = ""


@dataclass(slots=True, frozen=True, init=False)
class _CreatorAuthority:
    """What a key's creating member may do in the key's organization, now.

    A key acts as its creator, so its authority can never exceed theirs: the
    roles and permissions here are the creator's inside the organization
    (site-wide grants included, as for a session), and ``active`` says whether
    the creator is still an ACTIVE member there. Read on a miss, cached per
    (creator, organization), and dropped by every RBAC change, suspension,
    removal and revocation, so a demoted or suspended creator's keys follow them
    on the next request rather than at the end of a cache window.
    """

    roles: frozenset[str]
    permissions: frozenset[str]
    active: bool

    def __init__(
        self, roles: frozenset[str], permissions: frozenset[str], active: bool
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: the
        generated one of a frozen class reads a closure cell per field, and
        one is built on every authority miss, which a zero cache lifetime
        makes every request."""
        object_setattr(self, "roles", roles)
        object_setattr(self, "permissions", permissions)
        object_setattr(self, "active", active)


class OrgAPIKeyMixin(SignedAPIKeyMixin):
    """An API key owned by an organization and created by one of its members.

    Concrete models still declare their own ``TokenConfig`` exactly as
    :class:`~hyperdjango.signing.SignedAPIKeyMixin` requires — the signing keys
    and display prefix are an application's secret, not something a mixin can
    choose — and their own ``Meta.table``.

    ``created_by_user_id`` is cleared rather than cascaded: deleting an account
    must not silently delete the row that records the integration. It does stop
    the key: ``org_owned`` records, at minting, whether the key was issued to
    the organization itself (no creator) or to a member, and a member's key
    whose creator is gone is refused rather than read as an organization-owned
    key with no one's authority behind it. Use :meth:`revoke_for_member` to cut
    a departing member's access.
    """

    class Meta:
        abstract = True
        indexes = [
            # Uniqueness is (org_id, created_by_user_id, name) — one member may
            # hold a key named "ci" in every organization they belong to, but
            # not two in the same one. A plain unique_together cannot express
            # it: NULL never equals NULL in SQL, so an organization-owned key
            # (no creator) would be exempt from the constraint entirely. Two
            # partial unique indexes cover both halves, the second treating "no
            # creator" as a single owner per organization.
            #
            # Both are further restricted to is_active and to keys not yet
            # superseded: a revoked key keeps its row for audit but must not
            # reserve its name forever, and a rotated key keeps working through
            # its overlap window beside the successor that took over its name.
            Index(
                fields=("org_id", "created_by_user_id", "name"),
                unique=True,
                where=(
                    "is_active AND superseded_at IS NULL "
                    "AND created_by_user_id IS NOT NULL"
                ),
            ),
            Index(
                fields=("org_id", "name"),
                unique=True,
                where=(
                    "is_active AND superseded_at IS NULL AND created_by_user_id IS NULL"
                ),
            ),
            # One organization's keys, and one member's keys in it — the
            # listing and the revoke-on-exit read. Its org_id prefix is every
            # per-organization read of the table, so org_id has no index of
            # its own.
            Index(fields=("org_id", "created_by_user_id")),
        ]

    org_id: int = Field(foreign_key=Organization, on_delete="CASCADE")
    created_by_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    name: str = Field(default="")
    last_used_at: datetime | None = Field(default=None, editable=False)
    org_owned: bool = Field(default=False, editable=False)
    # A SERVICE ACCOUNT's role: the organization role an organization-owned key
    # acts as, by catalog name. Empty for a member's key (which acts as its
    # creator) and for an organization key minted without one (which passes no
    # permission at all). A key's authority is this role's permissions narrowed
    # by its scopes — never unbounded.
    service_role: str = Field(default="", editable=False)
    # Rotation: the key this one replaced, and — on the replaced key — when it
    # was superseded. A superseded key keeps authenticating only until its
    # expires_at, which rotation bounded to the overlap window.
    rotated_from_id: int | None = Field(default=None, editable=False)
    superseded_at: datetime | None = Field(default=None, editable=False)

    @classmethod
    async def generate(cls, db=None, **model_kwargs):
        """Mint a key, recording whether the organization itself owns it.

        ``org_owned`` is derived, never passed: a key minted with no creator is
        the organization's, and one minted for a member is theirs — including
        after their account is deleted and ``created_by_user_id`` is nulled,
        which is exactly when the difference decides whether it may work.
        """
        model_kwargs["org_owned"] = model_kwargs.get("created_by_user_id") is None
        return await super().generate(db=db, **model_kwargs)

    @classmethod
    async def revoke_for_member(
        cls, org_id: int, user_id: int, db=None, *, announce: bool = True
    ) -> int:
        """Deactivate every key ``user_id`` created in ``org_id``.

        Called when a member is removed from an organization: their keys are the
        one piece of access that outlives the membership row, and the middleware
        does not re-check membership per request. Keys the user created in OTHER
        organizations, and other members' keys in this one, are untouched.

        ``announce=False`` writes the rows and leaves the cache drop AND the
        ``api_key_revoked`` signal to the caller. A caller inside a transaction
        must use it: announcing before COMMIT lets a request on another
        connection re-read the still-active row and re-cache it, so the key
        outlives its own revocation by a TTL, and a receiver acting on the
        signal acts on a change a rollback can still erase.

        Returns the number of keys deactivated.
        """
        qs = cls.objects
        if db is not None:
            qs = qs.using(db)
        n = await qs.filter(
            org_id=org_id, created_by_user_id=user_id, is_active=True
        ).update(is_active=False)
        if announce:
            _notify_revocation(org_id=org_id, user_id=user_id)
            if n:
                await _announce_revocation(
                    org_id=org_id,
                    key_id=None,
                    key_prefix="",
                    count=n,
                    reason="member_removed",
                    db=db,
                )
        return n

    @classmethod
    async def deactivate(cls, key_id: int, db=None, *, announce: bool = True) -> bool:
        """Revoke one key by id and drop its cached verification at once.

        The single-key counterpart to :meth:`revoke_for_member`. Revoking with a
        bare queryset update writes the row but leaves ``OrgAPIKeyAuth`` serving
        the key from cache for up to one TTL; this is the path that does both.

        ``announce=False`` leaves the cache drop and the ``api_key_revoked``
        signal to a caller that is inside a transaction — see
        :meth:`revoke_for_member` for why that matters.

        Returns True when a live key was deactivated.
        """
        qs = cls.objects
        if db is not None:
            qs = qs.using(db)
        record = await qs.filter(id=key_id, is_active=True).first()
        if record is None:
            return False
        await qs.filter(id=key_id).update(is_active=False)
        if announce:
            _notify_revocation(key_hash=record.key_hash)
            await _announce_revocation(
                org_id=record.org_id,
                key_id=key_id,
                key_prefix=record.key_prefix,
                count=1,
                reason="revoked",
                db=db,
            )
        return True

    @classmethod
    async def touch_last_used(cls, instance, db=None) -> bool:
        """Record that a key was just used, at most once per minute.

        Returns True when a write happened. The throttle is read off the row's
        own ``last_used_at`` rather than in-process state, so it holds across
        workers, processes and restarts instead of degrading to one write per
        worker per minute.
        """
        return await touch_last_used(cls, instance, db=db)


@dataclass
class OrgAPIKeyAuth(SignedKeyAuth[_VerifiedKey, tuple[int, int], _CreatorAuthority]):
    """Middleware that turns an organization API key into an ``OrgPrincipal``.

    The shared key machinery — the verification maps, the per-thread front,
    the revocation fan-out, the ``last_used_at`` throttle — is
    :class:`~hyperdjango.auth.key_auth.SignedKeyAuth`'s, and its docstring is
    the account of what a hit and a miss cost and what each cache may hold.
    This class answers the organization's half: a key is refused when its
    creator's account is gone (401), and answered with 403 when its
    organization is out of service or its creator is no longer an active member
    there; its authority is the creator's inside the organization, or a service
    account's role's, narrowed by the key's scopes; and the principal it builds
    is ``request.api_principal`` as well as ``request.user``.

    Revocation inside this process — ``revoke_for_member``,
    :meth:`OrgAPIKeyMixin.deactivate`, ``OrgService.set_org_active``, or
    :meth:`OrgAPIKeyAuth.invalidate` by hand — drops the affected entries at
    once; a revocation performed by a different process is bounded by
    ``cache_ttl_seconds`` (``ORG_API_KEY_CACHE_TTL_SECONDS`` when unset).

    Attributes:
        model: The concrete ``OrgAPIKeyMixin`` model to verify against.
        (every other attribute is :class:`SignedKeyAuth`'s)
    """

    outcomes: ClassVar[_tel_metrics.CounterVec] = _api_key_auth_total

    model: type[OrgAPIKeyMixin]
    # A service account's authority, by (role, organization): the same facts a
    # creator's authority carries, for a key that acts as a role instead.
    _services: TTLCache[tuple[str, int], _CreatorAuthority] = field(
        init=False, repr=False, default=None
    )

    def _build_extra_caches(self) -> None:
        self._services = TTLCache(
            ttl=self.roles_ttl_seconds,
            max_entries=KEY_CACHE_MAX_ENTRIES,
            clock=self.clock,
        )

    def _cache_ttl_setting_name(self) -> str:
        return _CACHE_TTL_SETTING

    def _raw_key(self, request) -> str | None:
        """The organization key the request presents — none when an earlier
        establisher has admitted it already: a resource key read from its
        declared transport, which may be ``Authorization: Bearer`` on that
        transport's own paths (``KeyTransport.bearer``). One request, one key:
        the first establisher's."""
        if request.api_principal is not None:
            return None
        return extract_key(request, self.header, self.alt_header)

    def _configured_cache_ttl(self) -> float:
        # The setting name is spelled out rather than passed through the
        # constant: the gate that proves every declared setting has a reader
        # looks for a literal in the get_setting call, and a setting nobody can
        # see being read is how a setting quietly stops working.
        return float(get_setting("ORG_API_KEY_CACHE_TTL_SECONDS"))

    def _drop_authorities(self) -> None:
        """A creator's cached authority, and a service role's."""
        self._roles.invalidate()
        self._services.invalidate()

    @classmethod
    def invalidate(
        cls,
        *,
        key_hash: str | None = None,
        org_id: int | None = None,
        user_id: int | None = None,
    ) -> None:
        """Drop cached verifications across every live ``OrgAPIKeyAuth``.

        Call it after revoking a key or deactivating an organization by a route
        that does not go through :meth:`OrgAPIKeyMixin.revoke_for_member`,
        :meth:`OrgAPIKeyMixin.deactivate` or ``OrgService.set_org_active`` — a
        raw queryset update, say. Affects this process only; another process's
        cache clears when its own TTL elapses.
        """
        _notify_revocation(key_hash=key_hash, org_id=org_id, user_id=user_id)

    async def _creator_authority(self, user_id: int, org_id: int) -> _CreatorAuthority:
        async def build() -> _CreatorAuthority:
            # Resolved inside the builder, not beside it: a cache hit needs no
            # connection, and get_db() raises when none is configured, so
            # naming it unconditionally put a lookup on every request and made
            # a request that asks nothing of the database depend on one.
            conn = self.db if self.db is not None else get_db()
            membership = (
                await Membership.objects.using(conn)
                .filter(user_id=user_id, org_id=org_id)
                .first()
            )
            # One statement for the roles and the scoped permissions — the same
            # read a session login makes, so a key and a session of the same
            # member answer the same way.
            scoped = await PermissionChecker(conn).roles_and_scoped_permissions(
                user_id, permissions_in=TenantKey.org(org_id)
            )
            roles = org_role_set(
                scoped.roles_by_scope.get(TenantKey.org(org_id), ()),
                scoped.roles_by_scope.get(None, ()),
            )
            return _CreatorAuthority(
                roles=roles,
                permissions=frozenset(_dual_forms(set(scoped.permissions))),
                active=membership is not None
                and membership.state is MembershipState.ACTIVE,
            )

        return await self._roles.get((user_id, org_id), build)

    async def _service_authority(self, role: str, org_id: int) -> _CreatorAuthority:
        """What a service account holding ``role`` may do in ``org_id``, now.

        The role's group as the organization resolves it (its own role of that
        name, else the catalog template), and the permissions that group and
        its ancestors carry in the organization. Cached like a creator's
        authority, and dropped with it by every RBAC change; a role that no
        longer resolves grants nothing.
        """

        async def build() -> _CreatorAuthority:
            conn = self.db if self.db is not None else get_db()
            checker = PermissionChecker(conn)
            stored = role_group_name(role)
            group = await checker.get_group_by_name(
                stored, tenant=TenantKey.org(org_id)
            )
            if group is None or group.org_rank is None:
                group = await checker.get_group_by_name(stored, tenant=None)
            if group is None or group.org_rank is None:
                return _CreatorAuthority(
                    roles=frozenset(), permissions=frozenset(), active=True
                )
            ancestors = await checker.get_role_ancestors(group.id)
            grants = (
                await GroupPermission.objects.using(conn)
                .select_related("permission_id")
                .filter(group_id__in=ancestors)
                .filter(
                    Q(tenant_id=None)
                    | Q(tenant_kind=TenantKind.ORGANIZATION, tenant_id=org_id)
                )
                .all()
            )
            qualified = {
                f"{row.permission_id.model_name}.{row.permission_id.codename}"
                for row in grants
                if row.permission_id is not None
            }
            return _CreatorAuthority(
                roles=frozenset({role}),
                permissions=frozenset(_dual_forms(qualified)),
                active=True,
            )

        return await self._services.get((role, org_id), build)

    async def _verify(self, reference_hash: str, request) -> _VerifiedKey:
        """The uncached half: read the key row and its organization.

        Refuses by raising, naming the cause — unknown, revoked or expired.
        Those are three different answers to "why did my integration start
        failing at 02:00", and collapsing them into one None was why an
        operator could not answer it.

        Raising rather than returning None also means a refusal is never
        cached: the previous shape stored the None and relied on the caller
        invalidating it immediately afterwards.

        The fourth cause is the one it does NOT refuse. A key whose
        organization is out of service is verified and cached with
        ``org_is_active=False``; the caller raises the 403. The organization's
        state is a fact about the entry, re-read on every request that hits it,
        so an organization restored inside a TTL is served by the invalidation
        the restoring write performs rather than by a refusal this method would
        have had to guess the lifetime of.
        """
        qs = self.model.objects
        if self.db is not None:
            qs = qs.using(self.db)
        key = await qs.filter(key_hash=reference_hash).first()
        if key is None:
            await self._refuse(request, "unknown", 401, INVALID_KEY_DETAIL)
        if not key.is_active:
            await self._refuse(request, "revoked", 401, INVALID_KEY_DETAIL)
        if key.created_by_user_id is None and not key.org_owned:
            # A member's key whose creator's account was deleted: the foreign
            # key nulled the creator, and there is no authority left to act as.
            await self._refuse(request, "creator_gone", 401, INVALID_KEY_DETAIL)
        # TIMESTAMPTZ: an aware instant or None, compared as it is read.
        expires_at = key.expires_at
        if expires_at is not None and utc_now() > expires_at:
            await self._refuse(request, "expired", 401, INVALID_KEY_DETAIL)

        org_qs = Organization.objects
        if self.db is not None:
            org_qs = org_qs.using(self.db)
        # Only the two labels are read; the JSON blobs are not fetched to be
        # discarded. Whether it is in service is its status timeline, read
        # here — on a cache miss — and never per request: every lifecycle
        # change drops this cache for the organization when it commits.
        org = await org_qs.defer(*ORG_BLOB_COLUMNS).filter(id=key.org_id).first()
        if org is not None and not await in_service(self.db, org.id):
            org = None

        last_touch = float("-inf")
        if self.touch and org is not None:
            await self.model.touch_last_used(key, db=self.db)
            last_touch = touch_anchor(key.last_used_at, self.clock())

        return _VerifiedKey(
            key_id=key.id,
            org_id=key.org_id,
            user_id=key.created_by_user_id,
            scopes=parse_scopes(key.scopes),
            expires_at=expires_at,
            org_is_active=org is not None,
            # The organization row is already loaded to decide whether it is
            # active, and its slug and name are what every reader of a
            # membership shows a person. Reading them here costs nothing and
            # is the only chance: nothing downstream of the middleware has the
            # row, so a principal that leaves without them can never acquire
            # them. Empty when the organization is gone or inactive, which is
            # a request that is about to be refused.
            org_slug=org.slug if org is not None else "",
            org_name=org.name if org is not None else "",
            last_touch=last_touch,
            service_role=key.service_role or "",
        )

    async def _check_entry(self, entry: _VerifiedKey, request) -> None:
        """A key whose organization is out of service is answered 403.

        The organization's state is a fact about the cached entry, re-read on
        every request that misses the front, so an organization restored inside
        a TTL is served by the invalidation the restoring write performs rather
        than by a refusal :meth:`_verify` would have had to guess the lifetime
        of.
        """
        if not entry.org_is_active:
            await self._refuse(
                request,
                "org_inactive",
                403,
                "Organization inactive",
                context=f" org={entry.org_id}",
            )

    async def _admit(self, entry: _VerifiedKey, request, expiry: float) -> Admission:
        """The creator's authority in the organization (or the service role's),
        as the ``OrgPrincipal`` that is both the request's identity and its
        organization."""
        roles: frozenset[str] = frozenset()
        permissions: frozenset[str] = frozenset()
        if entry.user_id is None and entry.service_role:
            # A service account: an organization-owned key acting as its
            # declared role — that role's permissions in this organization,
            # narrowed further by the key's scopes where they are checked.
            service_key = (entry.service_role, entry.org_id)
            authority = self._services.peek(service_key)
            if authority is None:
                authority = await self._service_authority(
                    entry.service_role, entry.org_id
                )
            roles = authority.roles
            permissions = authority.permissions
            expiry = min(expiry, self._services.expiry_of(service_key))
        elif entry.user_id is not None:
            creator_key = (entry.user_id, entry.org_id)
            authority = self._roles.peek(creator_key)
            if authority is None:
                authority = await self._creator_authority(entry.user_id, entry.org_id)
            if not authority.active:
                # Suspended or no longer a member: the key acts as its creator,
                # and its creator may not act here.
                await self._refuse(
                    request,
                    "creator_inactive",
                    403,
                    "The key's creator is not an active member of this organization",
                    context=f" org={entry.org_id}",
                )
            roles = authority.roles
            permissions = authority.permissions
            expiry = min(expiry, self._roles.expiry_of(creator_key))

        # Built from this thread's own copies of the cached facts, because the
        # front hands this one object to every request this thread serves with
        # the key: a principal holding the shared entry's strings and sets
        # would put their reference counts back on every one of them.
        principal = OrgPrincipal(
            org_id=own_int(entry.org_id),
            user_id=own_int(entry.user_id),
            scopes=own_names(entry.scopes),
            # A key no member minted is the organization's own: a service
            # account, which no person holds.
            via=PrincipalVia.API_KEY
            if entry.user_id is not None
            else PrincipalVia.SERVICE,
            org_roles=own_names(roles),
            org_permissions=own_names(permissions),
            # The labels the organization row already gave up. A principal
            # answers `orgs` with a MembershipEntry like every other principal
            # does, and an entry with no slug and no name is one no reader can
            # display: the admin's organization switcher offered a key-
            # authenticated caller a blank row where its own organization
            # should be.
            org_slug=own_str(entry.org_slug),
            org_name=own_str(entry.org_name),
            key_id=own_int(entry.key_id),
            # Which kind of key ``key_id`` counts in: a resource key's ids are
            # its own table's (hyperdjango.orgs.resource_keys).
            key_table=self.model._meta.table,
        )
        # The principal is the request's identity as well as its organization.
        # Recording only the organization left request.user as SessionAuth left
        # it — an AnonymousUser — so the same accepted key passed the guard's
        # organization requirements and was refused as anonymous by every
        # reader that asks who the caller is. It answers both questions now,
        # from the one object.
        return Admission(principal=principal, api_principal=principal, expiry=expiry)


pin_class(OrgAPIKeyAuth)


# The middleware answers every key-authenticated request, and a hit hands the
# request the cached records its maps hold; each class is reached per request.
for _key_class in (OrgAPIKeyAuth, _VerifiedKey, _CreatorAuthority):
    pin_class(_key_class)

del _key_class


__all__ = ["OrgAPIKeyAuth", "OrgAPIKeyMixin"]
