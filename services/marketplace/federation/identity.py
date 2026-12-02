"""A router's identity: the ``/.well-known/irx`` document, ours and a peer's.

**Ours.** ``GET /.well-known/irx`` answers ``{"document": {...},
"signature": "<detached JWS>"}``: the document names the router
(``router_id = irx:<host>``, :data:`HOST`), its current and next public keys
(:func:`hyperdjango.jws.published_keys`, purpose :data:`PURPOSE`), the kids
it revoked, its endpoints (all on its own host) and a contact; the signature
is a detached compact JWS by the current key over the document's RFC 8785
canonical form, so a copy a transit relays is still verifiable. No host
configured, or no key valid now: 404 / 503 by name.

**A peer's.** :func:`verify_identity` reads a fetched document strictly and
refuses by name (:class:`IdentityRefused`): not one JSON object with
exactly ``document`` and ``signature``; a major version other than 1; a
``router_id`` other than the one expected of the host it was fetched from
(identity is bound to the TLS name); more than :data:`MAX_KEYS` keys or
:data:`MAX_REVOKED` revoked kids, a key that is not an Ed25519 signing JWK,
a kid listed twice; an endpoint on another host; a signature that does not
verify under the document's own unrevoked keys, at the verifier's instant.

The target policy (:func:`target_policy`) is production's (https, public
addresses) unless the development settings let loopback through.
"""

from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from hyperdjango.canonical import NotCanonical, jcs
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.jws import (
    Ed25519Key,
    JwsRefused,
    load_keyring,
    published_keys,
    revoked_kids,
    strict_json,
    verify,
)
from hyperdjango.types import JSONValue
from hyperdjango.webhooks import TargetPolicy

PURPOSE = "irx"
"""The purpose this router's signing keys are filed under."""

VERSION = "1.0"
MAX_KEYS = 16
MAX_REVOKED = 256
IDENTITY_PATH = "/.well-known/irx"
ENDPOINTS = (
    "feed",
    "snapshot",
    "quote",
    "inference",
    "requests",
    "statements",
    "wake",
)
_ENDPOINT_PATHS = frozendict(
    {
        "feed": "/irx/v1/feed",
        "wake": "/irx/v1/wake",
        "snapshot": "/irx/v1/snapshot",
        "quote": "/irx/v1/quote",
        "inference": "/v1/chat/completions",
        "requests": "/irx/v1/requests",
        "statements": "/irx/v1/statements",
    }
)

HOST = "IRX_HOST"
"""The setting: this router's host (``router.example.com``, with a port when
not the default) — its router id is ``irx:<host>``; empty: not a router."""
NAME = "IRX_NAME"
CONTACT = "IRX_CONTACT"
SCHEME = "IRX_SCHEME"
ALLOW_HTTP = "IRX_ALLOW_HTTP"
ALLOWED_PRIVATE_NETWORKS = "IRX_ALLOWED_PRIVATE_NETWORKS"
FETCH_TIMEOUT_MS = "IRX_FETCH_TIMEOUT_MS"
IDENTITY_MAX_BYTES = "IRX_IDENTITY_MAX_BYTES"

register_setting(
    SettingDefinition(
        name=HOST,
        type=str,
        default="",
        description="this router's host (its router id is irx:<host>); empty: "
        "the router takes no part in federation",
    )
)
register_setting(
    SettingDefinition(
        name=NAME, type=str, default="", description="this router's display name"
    )
)
register_setting(
    SettingDefinition(
        name=CONTACT,
        type=str,
        default="",
        description="how peering operators reach this router's (mailto: or https:)",
    )
)
register_setting(
    SettingDefinition(
        name=SCHEME,
        type=str,
        default="https",
        choices=frozenset({"https", "http"}),
        description="the scheme this router's endpoints are published under "
        "(http: development only)",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOW_HTTP,
        type=bool,
        default=False,
        description="development only: peers may be fetched over plain http",
    )
)
register_setting(
    SettingDefinition(
        name=ALLOWED_PRIVATE_NETWORKS,
        type=list,
        default=[],
        description="development only: CIDRs of non-public addresses a peer "
        "may be fetched at (routers on loopback)",
    )
)
register_setting(
    SettingDefinition(
        name=FETCH_TIMEOUT_MS,
        type=int,
        default=10_000,
        min_value=100,
        max_value=120_000,
        description="the deadline of one fetch from a peer router, in ms",
    )
)
register_setting(
    SettingDefinition(
        name=IDENTITY_MAX_BYTES,
        type=int,
        default=64 * 1024,
        min_value=1024,
        max_value=1024 * 1024,
        description="the largest identity document read from a peer",
    )
)


class IdentityRefused(ValueError):
    """A peer's identity document that is not accepted, by name."""


class NotARouter(LookupError):
    """This router takes no part in federation (``IRX_HOST`` unset)."""


class NoRouterKey(LookupError):
    """This router has no signing key valid now."""


def target_policy() -> TargetPolicy:
    """The addresses a peer may be fetched at: public ones over https, and
    the development networks the settings let through."""
    return TargetPolicy.from_named_settings(
        allow_http=ALLOW_HTTP, allowed_private_networks=ALLOWED_PRIVATE_NETWORKS
    )


def origin_of(base_url: str) -> tuple[str, str]:
    """``base_url`` as an origin — ``(scheme, host)`` with the host lower-case
    and its port when named — refused when it names a path, query,
    credentials or fragment."""
    try:
        parts = urlsplit(base_url)
        parts.port  # noqa: B018 — a malformed port raises here
    except ValueError as exc:
        raise IdentityRefused(f"base URL: {exc}") from None
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise IdentityRefused("base URL: an http(s) origin")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise IdentityRefused("base URL: an origin, with no path, query or fragment")
    if parts.username is not None or parts.password is not None:
        raise IdentityRefused("base URL: no credentials")
    return parts.scheme, parts.netloc.lower()


def router_id_of(host: str) -> str:
    return f"irx:{host}"


# ── Ours ─────────────────────────────────────────────────────────────────────


async def our_document(at: datetime, db: Database) -> dict[str, JSONValue]:
    """This router's identity document at ``at`` (module docstring)."""
    host = str(get_setting(HOST))
    if not host:
        raise NotARouter("IRX_HOST is not set: this router takes no part in federation")
    base = f"{get_setting(SCHEME)}://{host}"
    return {
        "irx": VERSION,
        "router_id": router_id_of(host),
        "name": str(get_setting(NAME)),
        "keys": [k.jwk() for k in await published_keys(PURPOSE, at, db)],
        "revoked_kids": await revoked_kids(PURPOSE, db),
        "endpoints": {name: base + _ENDPOINT_PATHS[name] for name in ENDPOINTS},
        "versions": [VERSION],
        "contact": str(get_setting(CONTACT)),
    }


async def signed_identity(at: datetime, db: Database) -> dict[str, JSONValue]:
    """Our document and its detached signature by the current key."""
    document = await our_document(at, db)
    try:
        ring = await load_keyring(PURPOSE, at, db)
    except LookupError as exc:
        raise NoRouterKey(str(exc)) from None
    return {
        "document": document,
        "signature": ring.sign(jcs(document), at=at, detached=True),
    }


# ── A peer's ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class VerifiedIdentity:
    """A peer's identity document that verified: who it is, its keys (the
    revoked ones included, marked), its endpoints and the document itself."""

    router_id: str
    name: str
    keys: tuple[Ed25519Key, ...]
    revoked: frozenset[str]
    endpoints: dict[str, str]
    document: dict[str, JSONValue]
    signed_by: str


def _text(value: JSONValue, what: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or not value.isprintable():
        raise IdentityRefused(f"{what}: printable text of at most {limit} characters")
    return value


def verify_identity(
    raw: bytes, *, host: str, at: datetime, scheme: str = "https"
) -> VerifiedIdentity:
    """A peer's fetched identity document, verified (module docstring) —
    every endpoint on the host AND the scheme it was fetched from (``http``
    endpoints of an https peer would carry our key and customers' prompts in
    the clear)."""
    try:
        envelope = strict_json(raw, "identity")
    except JwsRefused as exc:
        raise IdentityRefused(str(exc)) from None
    if not isinstance(envelope, dict) or set(envelope) != {"document", "signature"}:
        raise IdentityRefused("identity: an object of exactly document and signature")
    document = envelope["document"]
    signature = envelope["signature"]
    if not isinstance(document, dict) or not isinstance(signature, str):
        raise IdentityRefused("identity: a document object and a signature string")
    version = document.get("irx")
    if not isinstance(version, str) or version.split(".", 1)[0] != "1":
        raise IdentityRefused(f"identity: IRX version {version!r} is not 1.x")
    expected = router_id_of(host)
    if document.get("router_id") != expected:
        raise IdentityRefused(
            f"identity: router_id {str(document.get('router_id'))[:80]!r} is not "
            f"{expected!r}, the host it was fetched from"
        )
    keys_doc = document.get("keys")
    revoked_doc = document.get("revoked_kids", [])
    if not isinstance(keys_doc, list) or not 0 < len(keys_doc) <= MAX_KEYS:
        raise IdentityRefused(f"identity: 1 to {MAX_KEYS} keys")
    if not isinstance(revoked_doc, list) or len(revoked_doc) > MAX_REVOKED:
        raise IdentityRefused(f"identity: at most {MAX_REVOKED} revoked kids")
    keys: list[Ed25519Key] = []
    for jwk in keys_doc:
        if not isinstance(jwk, dict):
            raise IdentityRefused("identity: a key that is not an object")
        try:
            keys.append(Ed25519Key.from_jwk(jwk))
        except JwsRefused as exc:
            raise IdentityRefused(f"identity: {exc}") from None
    kids = [k.kid for k in keys]
    if len(set(kids)) != len(kids):
        raise IdentityRefused("identity: a kid listed twice")
    revoked = frozenset(_text(r, "revoked kid", 128) for r in revoked_doc)
    endpoints_doc = document.get("endpoints", {})
    if not isinstance(endpoints_doc, dict):
        raise IdentityRefused("identity: endpoints is an object")
    endpoints: dict[str, str] = {}
    for name, url in endpoints_doc.items():
        text = _text(url, f"endpoint {name[:40]}", 512)
        try:
            endpoint_scheme, endpoint_host = origin_of(
                "{0.scheme}://{0.netloc}".format(urlsplit(text))
            )
        except IdentityRefused, ValueError:
            raise IdentityRefused(
                f"identity: endpoint {name[:40]!r} is not a URL"
            ) from None
        if endpoint_host != host:
            raise IdentityRefused(
                f"identity: endpoint {name[:40]!r} is on {endpoint_host!r}, not {host!r}"
            )
        if endpoint_scheme != scheme:
            raise IdentityRefused(
                f"identity: endpoint {name[:40]!r} is {endpoint_scheme}, not {scheme}"
            )
        endpoints[name] = text
    usable = {k.kid: k for k in keys if k.kid not in revoked}
    try:
        verified = verify(signature, usable.get, at=at, payload=jcs(document))
    except (JwsRefused, NotCanonical) as exc:
        raise IdentityRefused(f"identity signature: {exc}") from None
    return VerifiedIdentity(
        router_id=expected,
        name=_text(document.get("name", ""), "name", 200),
        keys=tuple(keys),
        revoked=revoked,
        endpoints=endpoints,
        document=document,
        signed_by=verified.kid,
    )
