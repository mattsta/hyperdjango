"""User-owned API keys: a machine caller acting as a platform user.

``SignedAPIKeyMixin`` answers "is this key real and still valid" without a
database hit for a forgery. What it does not answer is "who is this key acting
as". :class:`UserAPIKeyMixin` answers it once for the common shape — a key
belongs to one ``hyper_users`` account — and :class:`UserAPIKeyAuth` turns a
verified key into that account's principal on ``request.user``.

The principal, :class:`UserKeyPrincipal`, answers the platform principal
surface the way a session of the same account would: its ``groups`` and
``permissions`` are the owner's, read from the RBAC tables by the same
statements a login reads them with, so ``Require.role``, ``Require.staff``,
``Require.permission`` and the REST permission classes decide a key caller
exactly as they decide the owner. Two things narrow it and nothing widens it:
the key's ``scopes`` narrow every permission check (``has_perm`` is the owner's
permission AND the key's scope — ``*`` grants every one), and an owner who is
no longer active authenticates no key at all.

Before this, an application whose API keys belonged to users had one way to
make a key identify somebody: ``APIKeyAuth(validate_func=...)``, a callable
that returned a bool. The request then carried ``api_key_valid=True`` and an
anonymous ``request.user``, so the application re-read the key, the account
and its roles in its own code — three queries a request, no cache, and a guard
that could only ask "is there a valid key" rather than "may this caller do
this". Every application that needed it wrote it again.

Verification, caching, the per-thread front, revocation and the
``last_used_at`` throttle are the shared machinery in
:mod:`hyperdjango.auth.key_auth`, the same code an organization key goes
through. An authorization change for the owner (any RBAC write, a password
change, an ended session) drops the cached authority through the platform's
session-invalidation hook; revoking a key through :meth:`UserAPIKeyMixin.deactivate`
or :meth:`UserAPIKeyMixin.revoke_for_user` drops its cached verification when
the revocation commits; anything else is bounded by ``USER_API_KEY_CACHE_TTL_SECONDS``
(the verification) and 30 seconds (the owner's authority).

Usage:
    from hyperdjango.auth.user_api_keys import UserAPIKeyAuth, UserAPIKeyMixin
    from hyperdjango.signing import api_key_signing_keys

    class ApiKey(UserAPIKeyMixin, TimestampMixin, Model):
        class Meta:
            table = "app_api_keys"

        class TokenConfig:
            keys = api_key_signing_keys("app_api_keys")
            key_display_prefix = "sk_app_"

    app.use(SessionAuth.from_settings())
    app.use(UserAPIKeyAuth(model=ApiKey))      # after SessionAuth

    @app.get("/api/admin/stats")
    @guard(Require.api_key(), Require.staff())
    async def stats(request): ...
"""

from dataclasses import dataclass
from datetime import datetime
from typing import ClassVar

from hyperdjango.auth.key_auth import (
    INVALID_KEY_DETAIL,
    Admission,
    SignedKeyAuth,
    notify_revocation,
    own_int,
    own_names,
    own_str,
    touch_anchor,
    touch_last_used,
)
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import MembershipEntry, PrincipalVia, User
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import get_db
from hyperdjango.guard.principals import register_principal_type
from hyperdjango.identity import has_scope, parse_scopes
from hyperdjango.immortal import object_setattr, pin_class
from hyperdjango.models import Field
from hyperdjango.signing import SignedAPIKeyMixin
from hyperdjango.telemetry import metrics as _tel_metrics

_user_api_key_auth_total = _tel_metrics.CounterVec(
    "hyperdjango_user_api_key_auth_total",
    "User-owned API-key authentication outcomes by result. 'forged' counts "
    "keys rejected by signature before any query, which is the only signal a "
    "credential sweep leaves",
    label_names=("result",),
)


@dataclass(slots=True, frozen=True, init=False)
class UserKeyPrincipal:
    """The platform user a user-owned API key acts as.

    Answers the whole platform principal surface — ``id``, ``username``,
    ``is_authenticated``, ``groups``, ``in_group``, ``has_perm``,
    ``is_staff`` — from facts materialized when the key was verified, so no
    reader queries anything and no reader branches on the type.

    Attributes:
        user_id: The owning account's id.
        user_name: The owning account's username (``username`` is the property
            every principal answers; this is the field behind it).
        user_email: The owning account's email.
        groups: The owner's platform RBAC groups, now.
        permissions: The owner's effective permissions, in both the
            ``model.codename`` and bare forms a session carries. Empty for a
            superuser, who is granted every permission by the ``superuser``
            group, as for a session.
        scopes: The key's scopes. ``{"*"}`` grants every permission the owner
            has; anything narrower grants only the permissions it names.
        key_id: The API key that established the principal.

    ``via`` is :attr:`PrincipalVia.API_KEY` for every one, so it is a class
    attribute rather than a field each principal stores.

    One is built per key a thread first answers and reused for every request
    that thread serves with the key, so the constructor is written out: the
    generated one of a frozen dataclass reached ``object.__setattr__`` through
    a closure cell once per field, and a shared cell does not parallelise.
    """

    user_id: int
    user_name: str
    user_email: str
    groups: frozenset[str]
    permissions: frozenset[str]
    scopes: frozenset[str]
    key_id: int

    via: ClassVar[PrincipalVia] = PrincipalVia.API_KEY

    def __init__(
        self,
        user_id: int,
        user_name: str,
        user_email: str,
        groups: frozenset[str],
        permissions: frozenset[str],
        scopes: frozenset[str],
        key_id: int,
    ) -> None:
        object_setattr(self, "user_id", user_id)
        object_setattr(self, "user_name", user_name)
        object_setattr(self, "user_email", user_email)
        object_setattr(self, "groups", groups)
        object_setattr(self, "permissions", permissions)
        object_setattr(self, "scopes", scopes)
        object_setattr(self, "key_id", key_id)

    # ── The platform principal surface ───────────────────────────────────

    @property
    def id(self) -> int:
        return self.user_id

    @property
    def pk(self) -> int:
        return self.user_id

    @property
    def username(self) -> str:
        return self.user_name

    @property
    def email(self) -> str:
        return self.user_email

    @property
    def first_name(self) -> str:
        return ""

    @property
    def last_name(self) -> str:
        return ""

    @property
    def full_name(self) -> str:
        return ""

    @property
    def last_login(self) -> None:
        return None

    @property
    def is_active(self) -> bool:
        """True by construction: an inactive owner authenticates no key."""
        return True

    @property
    def is_authenticated(self) -> bool:
        """True by construction: a principal exists only for an accepted key."""
        return True

    @property
    def is_anonymous(self) -> bool:
        return False

    @property
    def is_staff(self) -> bool:
        return "staff" in self.groups

    @property
    def is_superuser(self) -> bool:
        return "superuser" in self.groups

    def in_group(self, group_name: str) -> bool:
        """The owner's platform group membership, as a session answers it."""
        return group_name in self.groups

    def has_perm(self, perm: str) -> bool:
        """The owner holds ``perm`` (or is a superuser) AND the key's scopes
        grant it. Scopes narrow the owner's authority; they never widen it."""
        return (perm in self.permissions or "superuser" in self.groups) and has_scope(
            self.scopes, perm
        )

    def has_perms(self, perm_list: list[str]) -> bool:
        return all(self.has_perm(p) for p in perm_list)

    # A user-owned key is not organization-scoped: it is a member of none and
    # acts in none, whatever organizations its owner belongs to. A route that
    # needs an organization takes an organization key.

    @property
    def orgs(self) -> tuple[MembershipEntry, ...]:
        return ()

    @property
    def org_id(self) -> None:
        return None

    @property
    def org_roles(self) -> frozenset[str]:
        return frozenset()

    @property
    def org_permissions(self) -> frozenset[str]:
        return frozenset()

    def org_entry(self, org_id: int) -> None:
        return None

    def find_org(self, claim: str) -> None:
        return None

    def in_org_role(self, role: str) -> bool:
        return False

    def has_org_perm(self, perm: str) -> bool:
        return False

    def get(self, key: str, default: object = None) -> object:
        """Dict-like read for non-standard session keys, as the user types
        expose. A key carries no session, so there is nothing to find."""
        return default

    def model_dump(self) -> dict[str, int | str | bool | None]:
        return {
            "id": self.user_id,
            "username": self.user_name,
            "email": self.user_email,
            "is_active": True,
            "is_staff": self.is_staff,
            "is_superuser": self.is_superuser,
            "is_authenticated": True,
            "org_id": None,
        }

    def __str__(self) -> str:
        return self.user_name


class UserAPIKeyMixin(SignedAPIKeyMixin):
    """An API key owned by one platform user (``hyper_users``).

    Concrete models declare their own ``TokenConfig`` (the signing keys and
    display prefix are an application's secret) and ``Meta.table``. Deleting
    the account deletes its keys.

    Revoke through :meth:`deactivate` or :meth:`revoke_for_user`: they write
    the row AND drop every :class:`UserAPIKeyAuth`'s cached verification of it
    when the write commits. A bare queryset update leaves the key working from
    cache for up to ``USER_API_KEY_CACHE_TTL_SECONDS`` seconds.
    """

    class Meta:
        abstract = True

    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    name: str = Field(default="")
    last_used_at: datetime | None = Field(default=None, editable=False)

    @classmethod
    async def deactivate(
        cls, key_id: int, *, user_id: int | None = None, db=None
    ) -> bool:
        """Revoke one key by id — only ``user_id``'s key when given.

        Returns True when a live key was deactivated. Inside a transaction the
        cached verification is dropped when it commits, so a request on another
        connection cannot re-cache the still-active row behind the revocation.
        """
        conn = db if db is not None else get_db()
        qs = cls.objects.using(conn).filter(id=key_id, is_active=True)
        if user_id is not None:
            qs = qs.filter(user_id=user_id)
        rows = await qs.update(is_active=False, returning=["key_hash"])
        if not rows:
            return False
        key_hash = rows[0]["key_hash"]
        conn.on_commit(lambda: notify_revocation(UserAPIKeyAuth, key_hash=key_hash))
        return True

    @classmethod
    async def revoke_for_user(cls, user_id: int, db=None) -> int:
        """Deactivate every live key ``user_id`` owns; returns how many."""
        conn = db if db is not None else get_db()
        n = (
            await cls.objects.using(conn)
            .filter(user_id=user_id, is_active=True)
            .update(is_active=False)
        )
        conn.on_commit(lambda: notify_revocation(UserAPIKeyAuth, user_id=user_id))
        return n

    @classmethod
    async def touch_last_used(cls, instance, db=None) -> bool:
        """Record that a key was just used, at most once per minute."""
        return await touch_last_used(cls, instance, db=db)


@dataclass(slots=True)
class _UserVerifiedKey:
    """What a verified user key authorizes, with nothing mutable kept past the TTL.

    The key's id, owner, scopes and expiry are immutable for its lifetime; its
    ``is_active`` flag is encoded in the entry's existence, and revocation
    deletes the entry. ``last_touch`` is the one mutable field — the monotonic
    time ``last_used_at`` was last known to be current.
    """

    key_id: int
    user_id: int
    scopes: frozenset[str]
    expires_at: datetime | None
    last_touch: float


@dataclass(slots=True, frozen=True, init=False)
class _OwnerAuthority:
    """What a key's owner may do, now: their account's labels, platform groups
    and effective permissions, and whether the account is active.

    Read on a miss, cached per owner, and dropped by every RBAC change and
    every ended session, so a demoted or deactivated owner's keys follow them
    on the next request rather than at the end of a cache window.
    """

    username: str
    email: str
    groups: frozenset[str]
    permissions: frozenset[str]
    active: bool

    def __init__(
        self,
        username: str,
        email: str,
        groups: frozenset[str],
        permissions: frozenset[str],
        active: bool,
    ) -> None:
        """Written out: one is built per authority miss, which a zero cache
        lifetime makes every request."""
        object_setattr(self, "username", username)
        object_setattr(self, "email", email)
        object_setattr(self, "groups", groups)
        object_setattr(self, "permissions", permissions)
        object_setattr(self, "active", active)


_NO_AUTHORITY = _OwnerAuthority(
    username="", email="", groups=frozenset(), permissions=frozenset(), active=False
)


@dataclass
class UserAPIKeyAuth(SignedKeyAuth[_UserVerifiedKey, int, _OwnerAuthority]):
    """Middleware that turns a user-owned API key into a ``UserKeyPrincipal``.

    No key on the request → pass through untouched. A key that is forged,
    unknown, revoked or expired, or whose owner's account is inactive or gone
    → 401, fail closed. An accepted key sets ``request.user`` to the owner's
    principal (unless a session already identified the caller — the human
    stays the identity) and ``request.api_key_valid``.

    The verification maps, per-thread front and revocation fan-out are
    :class:`~hyperdjango.auth.key_auth.SignedKeyAuth`'s; see it for the cost
    of a hit and a miss.

    Attributes:
        model: The concrete ``UserAPIKeyMixin`` model to verify against.
        (every other attribute is :class:`SignedKeyAuth`'s; ``cache_ttl_seconds``
        defaults to ``USER_API_KEY_CACHE_TTL_SECONDS``)
    """

    outcomes: ClassVar[_tel_metrics.CounterVec] = _user_api_key_auth_total

    model: type[UserAPIKeyMixin]

    def __post_init__(self) -> None:
        if not issubclass(self.model, UserAPIKeyMixin):
            raise TypeError(
                f"UserAPIKeyAuth(model={self.model.__name__}) needs a "
                f"UserAPIKeyMixin model: the mixin is what names the key's "
                f"owner and what revokes it with the cache in step."
            )
        SignedKeyAuth.__post_init__(self)

    def _cache_ttl_setting_name(self) -> str:
        return "USER_API_KEY_CACHE_TTL_SECONDS"

    def _configured_cache_ttl(self) -> float:
        return float(get_setting("USER_API_KEY_CACHE_TTL_SECONDS"))

    @classmethod
    def invalidate(
        cls, *, key_hash: str | None = None, user_id: int | None = None
    ) -> None:
        """Drop cached verifications across every live ``UserAPIKeyAuth``.

        For a revocation made by a route other than
        :meth:`UserAPIKeyMixin.deactivate` / :meth:`UserAPIKeyMixin.revoke_for_user`.
        Affects this process only; another process's cache clears when its
        own TTL elapses.
        """
        notify_revocation(cls, key_hash=key_hash, user_id=user_id)

    async def _owner_authority(self, user_id: int) -> _OwnerAuthority:
        async def build() -> _OwnerAuthority:
            # Resolved inside the builder: a cache hit needs no connection.
            conn = self.db if self.db is not None else get_db()
            owner = await User.objects.using(conn).filter(id=user_id).first()
            if owner is None or not owner.is_active:
                return _NO_AUTHORITY
            # The same reads a login makes, so a key and a session of the same
            # account answer every requirement the same way.
            checker = PermissionChecker(conn)
            groups = frozenset(await checker.get_user_group_names(user_id))
            permissions: frozenset[str] = frozenset()
            if "superuser" not in groups:
                permissions = frozenset(await checker.effective_permission_names(owner))
            return _OwnerAuthority(
                username=owner.username,
                email=owner.email,
                groups=groups,
                permissions=permissions,
                active=True,
            )

        return await self._roles.get(user_id, build)

    async def _verify(self, reference_hash: str, request) -> _UserVerifiedKey:
        """Read the key row; refuse unknown, revoked and expired by name."""
        qs = self.model.objects
        if self.db is not None:
            qs = qs.using(self.db)
        key = await qs.filter(key_hash=reference_hash).first()
        if key is None:
            await self._refuse(request, "unknown", 401, INVALID_KEY_DETAIL)
        if not key.is_active:
            await self._refuse(request, "revoked", 401, INVALID_KEY_DETAIL)
        expires_at = key.expires_at
        if expires_at is not None and utc_now() > expires_at:
            await self._refuse(request, "expired", 401, INVALID_KEY_DETAIL)

        last_touch = float("-inf")
        if self.touch:
            await self.model.touch_last_used(key, db=self.db)
            last_touch = touch_anchor(key.last_used_at, self.clock())

        return _UserVerifiedKey(
            key_id=key.id,
            user_id=key.user_id,
            scopes=parse_scopes(key.scopes),
            expires_at=expires_at,
            last_touch=last_touch,
        )

    async def _admit(
        self, entry: _UserVerifiedKey, request, expiry: float
    ) -> Admission:
        """The owner's authority, now, as the principal the request carries."""
        authority = self._roles.peek(entry.user_id)
        if authority is None:
            authority = await self._owner_authority(entry.user_id)
        if not authority.active:
            # Deactivated or deleted: the key acts as its owner, and the owner
            # may not act at all.
            await self._refuse(request, "owner_inactive", 401, INVALID_KEY_DETAIL)
        # Built from this thread's own copies of the cached facts: the front
        # hands this one object to every request this thread serves with the
        # key, and a principal holding the shared entries' strings and sets
        # would put their reference counts back on every one of them.
        principal = UserKeyPrincipal(
            user_id=own_int(entry.user_id),
            user_name=own_str(authority.username),
            user_email=own_str(authority.email),
            groups=own_names(authority.groups),
            permissions=own_names(authority.permissions),
            scopes=own_names(entry.scopes),
            key_id=own_int(entry.key_id),
        )
        return Admission(
            principal=principal,
            api_principal=None,
            expiry=min(expiry, self._roles.expiry_of(entry.user_id)),
        )


pin_class(UserAPIKeyAuth)


# Declared to the guard so a chain handed a key principal evaluates it. Only
# this module builds one, so registration at import precedes every request that
# could carry one.
register_principal_type(UserKeyPrincipal, "a user-owned API-key principal")

# Built and read on the request path: the principal on every key request, the
# middleware and its cached records on every hit and miss.
for _key_class in (UserKeyPrincipal, UserAPIKeyAuth, _UserVerifiedKey, _OwnerAuthority):
    pin_class(_key_class)

del _key_class


__all__ = ["UserAPIKeyAuth", "UserAPIKeyMixin", "UserKeyPrincipal"]
