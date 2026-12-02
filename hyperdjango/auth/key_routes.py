"""Minting, listing and revoking the API keys a platform account owns.

:class:`~hyperdjango.auth.user_api_keys.UserAPIKeyMixin` is the key and
:class:`~hyperdjango.auth.user_api_keys.UserAPIKeyAuth` makes a presented key
its owner. What an application still wrote for itself was the three routes an
owner manages their keys through, and every copy decided the same questions
again — or did not: whether the plaintext key is ever shown twice, whether a
listing can leak the hash, who may revoke whose key, which scopes a key may
carry, when it expires, and what the audit trail says. Two services carried
their own copy; neither bounded a key's lifetime or the number of keys an
account could mint, and neither recorded a minting or a revocation.

This module is the one place those answers live:

* :func:`mint_user_api_key` — the one minting verb. The key's scopes are held
  to the set the application declared, its lifetime to
  ``USER_API_KEY_MAX_LIFETIME_SECONDS`` (every key expires; a mint that names no
  lifetime gets the maximum), and the owner's live keys to
  ``USER_API_KEY_MAX_ACTIVE`` under a lock on the owner's row, so two
  concurrent mints cannot both pass the cap. The plaintext key is returned
  once, in :class:`MintedUserAPIKey`, and never stored or logged.
* :func:`revoke_user_api_key` — revoke by the key's public id; the owner's own
  key, or anyone's when the caller manages others. The verification caches
  drop the key when the revocation commits.
* :func:`list_user_api_keys` — an account's live keys, newest first.
* :func:`mount_user_api_key_routes` — the three routes over those verbs, with
  typed request bodies and documented responses.

Both verbs write a :class:`~hyperdjango.security.SecurityEvent` row when an
audit log is installed (``API_KEY_CREATED`` / ``API_KEY_REVOKED``), naming the
key by its public id and display prefix.

A key cannot mint a key: minting needs the account's person (a session), so a
leaked key cannot make itself a successor that outlives its own revocation.
Nor revoke one: a key's scopes narrow what it may do, and a key scoped to
reading must not end its owner's other keys.

Usage:
    from hyperdjango.auth.key_routes import mount_user_api_key_routes

    mount_user_api_key_routes(
        app, model=ApiKey, prefix="/api/admin/keys", guard=Require.staff()
    )
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.auth.user_api_keys import UserAPIKeyMixin, UserKeyPrincipal
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, get_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.expressions import Q
from hyperdjango.guard import GuardRequirement, Require
from hyperdjango.guard import guard as guarded
from hyperdjango.identity import check_scope_name, parse_scopes
from hyperdjango.limits import bounded_row_id, max_limit
from hyperdjango.models import row_id_ceiling
from hyperdjango.openapi import api_output
from hyperdjango.public_id import IDMixin
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.router import Router
from hyperdjango.security import SecurityEvent, arecord_security_event
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField

#: The scope every permission of the owner's is granted by.
ALL_SCOPES = "*"

#: Longest scope name a declaration may use. Scopes are permission codenames
#: (``area.verb``, the platform's one scope form) or ``*``; the stored column
#: is their comma-joined list.
MAX_SCOPE_LENGTH = 100

#: Most scopes one application may declare (and so one key may carry).
MAX_DECLARED_SCOPES = 64

#: Longest name a key may be given.
MAX_KEY_NAME_LENGTH = 100


class UserAPIKeyMintBody(BaseModel):
    """What an owner asks for when minting a key.

    ``scopes`` empty means every scope the application declared. ``expires_in_seconds``
    is seconds from now; absent means ``USER_API_KEY_MAX_LIFETIME_SECONDS``.
    """

    name: str = VField(default="", max_length=MAX_KEY_NAME_LENGTH)
    scopes: list[str] = VField(default_factory=list, max_length=MAX_DECLARED_SCOPES)
    expires_in_seconds: int | None = VField(default=None, ge=1, le=315360000)


@dataclass(frozen=True, slots=True)
class MintedUserAPIKey:
    """A key just minted: the only value that ever carries the plaintext key.

    Attributes:
        key: The plaintext key. Shown to its owner once; only its hash is kept.
        id: The key's public id — what a revocation names.
        name: The owner's name for the key.
        key_prefix: The display fragment a listing shows in its place.
        scopes: The scopes the key carries, sorted.
        expires_at: The instant the key stops authenticating.
    """

    key: str
    id: str
    name: str
    key_prefix: str
    scopes: tuple[str, ...]
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class UserAPIKeyRoutes:
    """The paths :func:`mount_user_api_key_routes` registered.

    Attributes:
        collection: ``POST`` mints, ``GET`` lists.
        item: ``DELETE`` revokes; ``{kid}`` is the key's public id.
    """

    collection: str
    item: str


class MintedUserAPIKeySerializer(Serializer):
    """A freshly minted key — the one response that carries the key itself."""

    key: str = SerializerField(read_only=True)
    id: str = SerializerField(read_only=True)
    name: str = SerializerField(read_only=True)
    key_prefix: str = SerializerField(read_only=True)
    scopes: list[str] = SerializerField(read_only=True, source="scope_list")
    expires_at: datetime = SerializerField(read_only=True)

    def scope_list(self, obj: MintedUserAPIKey) -> list[str]:
        return list(obj.scopes)


class UserAPIKeySerializer(Serializer):
    """A key as a listing shows it: its prefix, never the key or its hash."""

    id: str = SerializerField(read_only=True, source="public_id")
    name: str = SerializerField(read_only=True)
    key_prefix: str = SerializerField(read_only=True)
    scopes: list[str] = SerializerField(read_only=True, source="scope_list")
    is_active: bool = SerializerField(read_only=True)
    expires_at: datetime | None = SerializerField(read_only=True, allow_null=True)
    last_used_at: datetime | None = SerializerField(read_only=True, allow_null=True)

    def public_id(self, obj: IDMixin) -> str:
        return obj.get_external_id()

    def scope_list(self, obj: UserAPIKeyMixin) -> list[str]:
        return sorted(parse_scopes(obj.scopes))


class UserAPIKeyListSerializer(Serializer):
    """An account's live keys, newest first — the listing's documented shape.

    As for every platform page serializer, the elements are serialized by
    :class:`UserAPIKeySerializer` before they are put in the page; this class
    states the shape the OpenAPI document gives it.
    """

    keys: list[UserAPIKeySerializer] = SerializerField(read_only=True)


def _refuse(field: str, message: str, status: int = 400) -> HTTPException:
    return HTTPException(status, message, errors={field: [message]})


def declared_scopes(scopes: Iterable[str]) -> frozenset[str]:
    """The scope set an application declares, checked once where it is declared.

    A scope is stored in a comma-joined column and compared by exact name, so
    a name holding a comma or whitespace, an empty one or an overlong one
    could never be granted as written and is refused by name here.

    Raises:
        ValueError: The set is empty, too large, or a name is unusable.
    """
    names = frozenset(scopes)
    if not names:
        raise ValueError("an API key scope set needs at least one scope ('*' for all)")
    if len(names) > MAX_DECLARED_SCOPES:
        raise ValueError(
            f"an API key scope set holds at most {MAX_DECLARED_SCOPES} scopes, "
            f"got {len(names)}"
        )
    for name in names:
        if (
            not name
            or len(name) > MAX_SCOPE_LENGTH
            or "," in name
            or name != name.strip()
            or any(ch.isspace() or ord(ch) < 0x20 for ch in name)
        ):
            raise ValueError(
                f"API key scope {name[:MAX_SCOPE_LENGTH]!r} is not usable: a scope "
                f"is a non-empty name of at most {MAX_SCOPE_LENGTH} characters "
                f"with no comma or whitespace"
            )
        check_scope_name(name)
    return names


def _granted_scopes(requested: list[str], allowed: frozenset[str]) -> frozenset[str]:
    """The scopes a key is minted with: the requested ones, each declared."""
    if not requested:
        return allowed
    chosen = frozenset(requested)
    if not chosen <= allowed:
        raise _refuse(
            "scopes",
            "A requested scope is not one this application issues. Allowed: "
            + ", ".join(sorted(allowed)),
        )
    return chosen


def _lifetime(expires_in_seconds: int | None) -> timedelta:
    """The key's lifetime: the one asked for, within the configured maximum."""
    ceiling = int(get_setting("USER_API_KEY_MAX_LIFETIME_SECONDS"))
    if expires_in_seconds is None:
        return timedelta(seconds=ceiling)
    if expires_in_seconds < 1 or expires_in_seconds > ceiling:
        raise _refuse(
            "expires_in_seconds",
            f"A key expires between 1 and {ceiling} seconds from now "
            f"(USER_API_KEY_MAX_LIFETIME_SECONDS).",
        )
    return timedelta(seconds=expires_in_seconds)


def _require_key_model(model: type) -> None:
    if not (issubclass(model, UserAPIKeyMixin) and issubclass(model, IDMixin)):
        raise TypeError(
            f"{model.__name__} is not a user-owned key model with public ids: the "
            f"key verbs need a UserAPIKeyMixin model (the owner and the revocation "
            f"with its cache) that is also an IDMixin model (a revocation names "
            f"the key by its public id, never its row id)."
        )


async def mint_user_api_key(
    model: type[UserAPIKeyMixin],
    user_id: int,
    *,
    name: str = "",
    scopes: Iterable[str] = (ALL_SCOPES,),
    allowed_scopes: Iterable[str] = (ALL_SCOPES,),
    expires_in_seconds: int | None = None,
    request: Request | None = None,
    db: Database | None = None,
) -> MintedUserAPIKey:
    """Mint a key for account ``user_id``. The one minting authority.

    ``scopes`` must lie within ``allowed_scopes`` (empty means all of them).
    ``expires_in_seconds`` is seconds from now, at most ``USER_API_KEY_MAX_LIFETIME_SECONDS``;
    None means that maximum. The owner's row is locked while their live keys
    are counted against ``USER_API_KEY_MAX_ACTIVE`` and the key is written, so
    the cap holds under concurrent mints.

    Raises:
        HTTPException: 400 naming ``scopes``, ``expires_in_seconds`` or ``name``; 404
            when the account does not exist or is inactive; 409 when the
            account already holds its maximum of live keys.
    """
    _require_key_model(model)
    if len(name) > MAX_KEY_NAME_LENGTH:
        raise _refuse(
            "name", f"A key name is at most {MAX_KEY_NAME_LENGTH} characters."
        )
    granted = _granted_scopes(list(scopes), declared_scopes(allowed_scopes))
    lifetime = _lifetime(expires_in_seconds)
    cap = int(get_setting("USER_API_KEY_MAX_ACTIVE"))
    conn = db if db is not None else get_db()
    async with conn.transaction() as tx:
        owner = (
            await User.objects.using(tx).filter(id=user_id).select_for_update().first()
        )
        if owner is None or not owner.is_active:
            raise HTTPException(404, "Account not found")
        now = utc_now()
        live = (
            await model.objects.using(tx)
            .filter(user_id=user_id, is_active=True)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .count()
        )
        if live >= cap:
            raise HTTPException(
                409,
                f"This account already holds {cap} live API keys "
                f"(USER_API_KEY_MAX_ACTIVE); revoke one first.",
            )
        result = await model.generate(
            db=tx,
            user_id=user_id,
            name=name,
            scopes=",".join(sorted(granted)),
            expires_at=now + lifetime,
        )
    instance = result.instance
    minted = MintedUserAPIKey(
        key=result.raw_key,
        id=instance.get_external_id(),
        name=instance.name,
        key_prefix=instance.key_prefix,
        scopes=tuple(sorted(granted)),
        expires_at=instance.expires_at,
    )
    await arecord_security_event(
        SecurityEvent.API_KEY_CREATED,
        request,
        user_id=user_id,
        detail=f"key {minted.id} ({minted.key_prefix}) scopes={','.join(minted.scopes)}",
    )
    return minted


async def revoke_user_api_key(
    model: type[UserAPIKeyMixin],
    public_id: str,
    *,
    actor_id: int,
    any_owner: bool = False,
    request: Request | None = None,
    db: Database | None = None,
) -> bool:
    """Revoke the key ``public_id`` names — ``actor_id``'s own, or anyone's when
    ``any_owner``. Returns False when there is no such live key the actor may
    revoke (an id that does not decode is one of those)."""
    _require_key_model(model)
    try:
        key_id = model.decode_external_id(public_id)
    except ValueError:
        return False
    revoked = await model.deactivate(
        key_id, user_id=None if any_owner else actor_id, db=db
    )
    if revoked:
        await arecord_security_event(
            SecurityEvent.API_KEY_REVOKED,
            request,
            user_id=actor_id,
            detail=f"key {public_id[:64]}",
        )
    return revoked


async def list_user_api_keys(
    model: type[UserAPIKeyMixin], user_id: int, *, db: Database | None = None
) -> list[UserAPIKeyMixin]:
    """``user_id``'s active keys, newest first, one bounded page."""
    _require_key_model(model)
    qs = model.objects if db is None else model.objects.using(db)
    return (
        await qs.filter(user_id=user_id, is_active=True)
        .order_by("-id")
        .limit(max_limit())
        .all()
    )


def mount_user_api_key_routes(
    app: HyperApp | Router,
    *,
    model: type[UserAPIKeyMixin],
    prefix: str = "/api/keys",
    guard: GuardRequirement | tuple[GuardRequirement, ...] = Require.authenticated(),
    staff_manage_others: bool = False,
    scopes: Iterable[str] = (ALL_SCOPES,),
) -> UserAPIKeyRoutes:
    """Register the key-management routes for ``model`` under ``prefix``.

    ====================  ======================================================
    ``POST {prefix}``     201 :class:`MintedUserAPIKeySerializer` — the key, once;
                          400 naming ``scopes`` / ``expires_in_seconds`` / ``name``;
                          403 when the caller is itself an API key; 409 at
                          ``USER_API_KEY_MAX_ACTIVE``
    ``GET {prefix}``      200 ``{"keys": [...]}`` — the caller's live keys;
                          ``?user_id=`` names another account's when
                          ``staff_manage_others`` and the caller is staff
    ``DELETE {prefix}/{kid}``  204; 404 for a key that is not the caller's
                          (anyone's, for staff when ``staff_manage_others``)
    ====================  ======================================================

    ``guard`` is every route's requirement (one, or a tuple); the mint body is a
    typed parameter, so it is validated before the handler runs and
    documented in OpenAPI with the responses. ``scopes`` is the set a key may
    be minted with.

    Raises:
        TypeError: ``model`` is not a ``UserAPIKeyMixin`` + ``IDMixin`` model.
        ValueError: ``scopes`` is not a usable scope set.
    """
    _require_key_model(model)
    allowed = declared_scopes(scopes)
    requirements = guard if isinstance(guard, tuple) else (guard,)
    routes = UserAPIKeyRoutes(collection=prefix, item=f"{prefix}/{{kid}}")

    def caller_id(request: Request) -> int:
        # The guard is the application's; a requirement that admits an
        # anonymous caller must not reach a verb that acts as somebody.
        user = request.user
        if user is None or not user.is_authenticated:
            raise HTTPException(401, "Authentication required")
        return user.id

    def manages_others(request: Request) -> bool:
        return staff_manage_others and request.user.in_group("staff")

    async def mint(request: Request, body: UserAPIKeyMintBody) -> Response:
        """Mint an API key for the signed-in account.

        The key is in this response only; it cannot be recovered later.
        """
        user_id = caller_id(request)
        if isinstance(request.user, UserKeyPrincipal):
            raise HTTPException(
                403, "An API key cannot mint an API key; sign in to mint one."
            )
        minted = await mint_user_api_key(
            model,
            user_id,
            name=body.name,
            scopes=body.scopes,
            allowed_scopes=allowed,
            expires_in_seconds=body.expires_in_seconds,
            request=request,
        )
        return Response.json(MintedUserAPIKeySerializer(obj=minted).data, status=201)

    async def listing(request: Request) -> Response:
        """The account's live API keys (display prefixes only, never a key)."""
        owner = caller_id(request)
        named = request.query("user_id")
        if named is not None:
            if not manages_others(request):
                raise HTTPException(403, "Only staff list another account's keys")
            owner = bounded_row_id(named, name="user_id", hi=row_id_ceiling(User))
        keys = await list_user_api_keys(model, owner)
        return Response.json({"keys": UserAPIKeySerializer(obj=keys, many=True).data})

    async def revoke(request: Request, kid: str) -> Response:
        """Revoke one API key by its public id.

        A signed-in account only, as for minting: a key's scopes narrow what
        it may do, and revoking is a write -- a key scoped to reading must
        not end its owner's other keys (their automation) because the route's
        guard is a reader's."""
        if isinstance(request.user, UserKeyPrincipal):
            raise HTTPException(
                403, "An API key cannot revoke an API key; sign in to revoke one."
            )
        revoked = await revoke_user_api_key(
            model,
            kid,
            actor_id=caller_id(request),
            any_owner=manages_others(request),
            request=request,
        )
        if not revoked:
            raise HTTPException(404, "Key not found")
        return Response.empty()

    app.post(routes.collection)(
        guarded(*requirements)(api_output(MintedUserAPIKeySerializer)(mint))
    )
    app.get(routes.collection)(
        guarded(*requirements)(api_output(UserAPIKeyListSerializer)(listing))
    )
    app.delete(routes.item)(guarded(*requirements)(revoke))
    return routes


__all__ = [
    "ALL_SCOPES",
    "MintedUserAPIKey",
    "MintedUserAPIKeySerializer",
    "UserAPIKeyListSerializer",
    "UserAPIKeyMintBody",
    "UserAPIKeyRoutes",
    "UserAPIKeySerializer",
    "declared_scopes",
    "list_user_api_keys",
    "mint_user_api_key",
    "mount_user_api_key_routes",
    "revoke_user_api_key",
]
