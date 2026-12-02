"""Client applications: a customer's registered applications and key bindings.

A customer organization registers its applications
(:class:`~services.marketplace.models.ClientApp`) — at most
:data:`MAX_CLIENT_APPS_PER_ORG` — and may bind any of its keys to one
(:class:`~services.marketplace.models.KeyAppBinding`). Every accepted request
is attributed to one registered, active app of the organization that pays for
it, or to none, and the answer is frozen on its snapshot
(``RequestSnapshot.client_app_id``): a later rename, retirement or rebinding
never reaches a request already accepted.

This module is the verbs (register, rename, retire, bind, unbind) and the
organization's reads of its apps. How accept attributes a request — the
precedence, the per-organization table, the hostile-header rules — is
:mod:`services.marketplace.client_app_attribution`, which the accept path
imports instead of this module. Every verb here raises the named generation
the attribution table is keyed by
(:func:`~services.marketplace.client_app_attribution.bump_generation`) in
its own transaction, so a change reaches accept in this process at once and
in every other within the table's recheck interval.

Disclosure: an app is its organization's. Its name, origin and bindings are
shown to the organization's members (and the operator); a provider is never
told which application sent a request it served, and every verb here answers
another organization's app, or key, with the 404 of one that does not exist.

Usage:
    app = await register_app(org_id, ClientAppSpec("checkout", "Checkout"), by=uid, db=db)
    await bind_key(org_id, key_id, "checkout", by=uid, db=db)
"""

import re
import sys
from dataclasses import dataclass

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import locked_key
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.client_app_attribution import (
    HTTPS,
    SLUG_MAX,
    bump_generation,
    request_origin,
)
from services.marketplace.models import ClientApp, ClientAppState, KeyAppBinding

MAX_CLIENT_APPS_PER_ORG = 64
"""The most applications one organization may register, retired ones
included — the bound on the application cells its traffic can make."""

DISPLAY_NAME_MAX = 120

_SLUG = immortal(re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\Z"))
_LOCK = "mkt.client_apps"
_HTTPS_LEN = len(HTTPS)

_THIS = sys.modules[__name__]


# ── Refusals ─────────────────────────────────────────────────────────────────


class ClientAppRefused(ValueError):
    """A client-app verb asked for something malformed (400)."""


class ClientAppConflict(ValueError):
    """A client-app verb that would contradict what is registered (409): a
    slug or origin already taken, the organization's cap reached, a retired
    app bound or renamed."""


class ClientAppNotFound(LookupError):
    """No such app — or key — of the acting organization (404)."""


register_exception_status(ClientAppRefused, 400, safe_detail=True)
register_exception_status(ClientAppConflict, 409, safe_detail=True)
register_exception_status(ClientAppNotFound, 404, safe_detail=True)


# ── Origins ──────────────────────────────────────────────────────────────────


def app_origin(raw: str) -> str:
    """A registered app's origin as it is stored — refused by name
    (:class:`ClientAppRefused`) unless it is an https origin and nothing
    more: no path past ``/``, no query, no fragment, no credentials. Empty
    for an app matched by no Referer."""
    if not raw:
        return ""
    origin = request_origin(raw)
    if origin is None:
        raise ClientAppRefused(
            "origin must be an https origin (https://host or https://host:port)"
        )
    tail = raw[_HTTPS_LEN:].partition("/")[2]
    if tail or any(mark in raw for mark in "?#"):
        raise ClientAppRefused(
            "origin is scheme, host and port only — no path, query or fragment"
        )
    return origin


def _slug(raw: str) -> str:
    if not _SLUG.match(raw):
        raise ClientAppRefused(
            f"an application slug is 1 to {SLUG_MAX} lowercase letters, digits "
            "and hyphens, starting and ending with a letter or digit"
        )
    return raw


def _display_name(raw: str) -> str:
    name = raw.strip()
    if not name or len(name) > DISPLAY_NAME_MAX or not name.isprintable():
        raise ClientAppRefused(
            f"an application's display name is 1 to {DISPLAY_NAME_MAX} "
            "printable characters"
        )
    return name


# ── Verbs ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ClientAppSpec:
    """An app to register: its slug (how a request names it), display name,
    https origin (for Referer matching; empty for none) and whether the
    organization lets a public leaderboard show it by name."""

    slug: str
    display_name: str
    origin: str = ""
    public: bool = False


def app_json(app: ClientApp, keys: list[int] | None = None) -> dict[str, JSONValue]:
    """An app as its organization sees it; ``keys`` the ids of the
    keys bound to it now."""
    return {
        "slug": app.slug,
        "display_name": app.display_name,
        "origin": app.origin,
        "public": app.public,
        "state": app.state.value,
        "created_at": app.created_at.isoformat(),
        "keys": [] if keys is None else keys,
    }


async def _owned_app(org_id: int, slug: str, db: Database) -> ClientApp:
    app = await ClientApp.objects.using(db).filter(org_id=org_id, slug=slug).first()
    if app is None:
        raise ClientAppNotFound(f"application {slug!r} does not exist")
    return app


async def _origin_taken(org_id: int, origin: str, db: Database) -> None:
    if not origin:
        return
    taken = (
        await ClientApp.objects.using(db)
        .filter(org_id=org_id, origin=origin, state=ClientAppState.ACTIVE)
        .first()
    )
    if taken is not None:
        raise ClientAppConflict(
            f"origin {origin} is already application {taken.slug!r}'s; one "
            "origin attributes to one application"
        )


async def register_app(
    org_id: int, spec: ClientAppSpec, *, by: int | None, db: Database
) -> ClientApp:
    """Register an application of ``org_id``. Refused 400 for a malformed
    slug, name or origin; 409 for a slug the organization used before, an
    origin an active app already has, or an organization at
    :data:`MAX_CLIENT_APPS_PER_ORG`."""
    slug = _slug(spec.slug)
    name = _display_name(spec.display_name)
    origin = app_origin(spec.origin)
    async with db.transaction():
        await locked_key(db, _LOCK, org_id)
        held = await ClientApp.objects.using(db).filter(org_id=org_id).count()
        if held >= MAX_CLIENT_APPS_PER_ORG:
            raise ClientAppConflict(
                f"this organization has registered {held} applications, as many "
                f"as one organization may ({MAX_CLIENT_APPS_PER_ORG})"
            )
        if await ClientApp.objects.using(db).filter(org_id=org_id, slug=slug).exists():
            raise ClientAppConflict(f"application {slug!r} is already registered")
        await _origin_taken(org_id, origin, db)
        app = ClientApp(
            org_id=org_id,
            slug=slug,
            display_name=name,
            origin=origin,
            public=spec.public,
            created_by=by,
        )
        await app.save(db=db)
        await bump_generation(org_id, db)
    return app


async def rename_app(
    org_id: int, slug: str, display_name: str, *, db: Database
) -> ClientApp:
    """Give ``org_id``'s app ``slug`` a new display name. Its slug — how
    requests name it — never changes."""
    name = _display_name(display_name)
    async with db.transaction():
        await locked_key(db, _LOCK, org_id)
        app = await _owned_app(org_id, slug, db)
        if app.state is ClientAppState.RETIRED:
            raise ClientAppConflict(f"application {slug!r} is retired")
        await (
            authority_objects(ClientApp, _THIS)
            .using(db)
            .filter(id=app.id)
            .update(display_name=name)
        )
        await bump_generation(org_id, db)
    app.display_name = name
    return app


async def retire_app(
    org_id: int, slug: str, *, by: int | None, db: Database
) -> ClientApp:
    """Retire ``org_id``'s app ``slug``: it attributes no new request, the
    bindings to it end now, and the requests it was given keep it. Final —
    its slug stays the organization's."""
    async with db.transaction():
        await locked_key(db, _LOCK, org_id)
        app = await _owned_app(org_id, slug, db)
        if app.state is ClientAppState.RETIRED:
            return app
        await (
            authority_objects(ClientApp, _THIS)
            .using(db)
            .filter(id=app.id)
            .update(state=ClientAppState.RETIRED)
        )
        bound = (
            await KeyAppBinding.objects.using(db)
            .filter(app_id=app.id)
            .current(utc_now())
            .all()
        )
        for binding in bound:
            await KeyAppBinding.close(
                {"key_id": binding.key_id},
                by=by,
                reason=f"application {slug} retired",
                db=db,
            )
        await bump_generation(org_id, db)
    app.state = ClientAppState.RETIRED
    return app


async def _owned_key(org_id: int, key_id: int, db: Database) -> OrgAPIKey:
    key = await OrgAPIKey.objects.using(db).filter(id=key_id, org_id=org_id).first()
    if key is None:
        raise ClientAppNotFound("that key does not exist")
    return key


async def bind_key(
    org_id: int, key_id: int, slug: str, *, by: int | None, db: Database
) -> KeyAppBinding:
    """Bind ``org_id``'s key to its app ``slug`` from now: every request the
    key sends is that app's. Replaces the key's binding in force, if any.
    Refused 404 for a key or app that is not the organization's, 409 for a
    retired app or a revoked key."""
    async with db.transaction():
        await locked_key(db, _LOCK, org_id)
        key = await _owned_key(org_id, key_id, db)
        if not key.is_active:
            raise ClientAppConflict("that key is revoked")
        app = await _owned_app(org_id, slug, db)
        if app.state is ClientAppState.RETIRED:
            raise ClientAppConflict(f"application {slug!r} is retired")
        current = (
            await KeyAppBinding.objects.using(db)
            .filter(key_id=key.id)
            .current(utc_now())
            .first()
        )
        if current is not None and current.app_id == app.id:
            return current
        if current is None:
            binding = await KeyAppBinding.open(
                {"key_id": key.id},
                valid_until=None,
                db=db,
                app_id=app.id,
                created_by=by,
            )
        else:
            binding = await KeyAppBinding.replace(
                {"key_id": key.id},
                valid_until=None,
                by=by,
                reason=f"bound to {slug}",
                db=db,
                app_id=app.id,
                created_by=by,
            )
        await bump_generation(org_id, db)
    return binding


async def unbind_key(org_id: int, key_id: int, *, by: int | None, db: Database) -> bool:
    """End ``org_id``'s key's binding now; whether one was in force."""
    async with db.transaction():
        await locked_key(db, _LOCK, org_id)
        key = await _owned_key(org_id, key_id, db)
        ended = await KeyAppBinding.close(
            {"key_id": key.id}, by=by, reason="unbound", db=db
        )
        if ended is not None:
            await bump_generation(org_id, db)
    return ended is not None


async def org_apps(org_id: int, db: Database) -> list[dict[str, JSONValue]]:
    """``org_id``'s applications, oldest first, each with the ids of
    the keys bound to it now — bounded by the cap."""
    apps = (
        await ClientApp.objects.using(db)
        .filter(org_id=org_id)
        .order_by("id")
        .limit(MAX_CLIENT_APPS_PER_ORG)
        .all()
    )
    keys: dict[int, list[int]] = {app.id: [] for app in apps}
    if apps:
        bindings = (
            await KeyAppBinding.objects.using(db)
            .filter(app_id__in=list(keys))
            .current(utc_now())
            .order_by("key_id")
            .all()
        )
        for binding in bindings:
            keys[binding.app_id].append(binding.key_id)
    return [app_json(app, keys[app.id]) for app in apps]


async def app_slugs(ids: set[int], db: Database) -> dict[int, str]:
    """The slugs of the apps ``ids`` names — for the organization's own
    views of its requests."""
    if not ids:
        return {}
    rows = await ClientApp.objects.using(db).filter(id__in=sorted(ids)).all()
    return {row.id: row.slug for row in rows}
