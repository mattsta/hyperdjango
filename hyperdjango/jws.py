"""Signatures any third party can verify: compact JWS with EdDSA (Ed25519).

The platform's other signatures are HMAC (``native._crypto``): whoever can
verify one can make one, so a signed document can be checked only by the
parties that share its key. A document one router publishes and another
relays — an advertisement, a usage receipt, the router's own identity — must
be checkable by a third party that shares nothing with its author. That is a
public-key signature: RFC 7515 compact JWS, algorithm ``EdDSA`` over Ed25519
(RFC 8037), through ``cryptography`` (OpenSSL).

**What a token is.** ``<header>.<payload>.<signature>``, each base64url with
no padding; the header is a JSON object naming ``alg`` (always ``EdDSA``) and
``kid`` (which key signed it). A detached token (RFC 7515 appendix F) leaves
the payload out — ``<header>..<signature>`` — and the verifier supplies the
payload it holds (a document served beside its signature).

**What verification refuses, by name** (:class:`JwsRefused`, reason
:class:`JwsRefusal`): a token past :data:`JWS_MAX_BYTES`; a part that is not
strict base64url (padding, a foreign character, non-canonical trailing
bits); a header that is not one JSON object, repeats a name, or carries a
non-finite number; any ``alg`` but ``EdDSA`` (``none``, ``HS256`` — no
algorithm is chosen by the token); a ``kid`` the resolver does not know, or
a key outside its validity window at the verifier's instant; a ``crit``
naming a header the caller does not understand (or a standard one, or one
not present); the unencoded-payload extension (``b64``); a detached token
without the payload, or a payload given for a token that carries one; and a
signature that does not verify.

**Canonical payloads.** A payload re-serialized by a relay must still verify,
so signed JSON is canonical: :func:`hyperdjango.canonical.jcs` is RFC 8785
(JSON Canonicalization Scheme) — object members sorted by their UTF-16 code
units, no whitespace, strings escaped minimally, numbers in ECMAScript's
shortest form; an integer beyond ±(2⁵³−1), a non-finite float or a Decimal
(money travels as decimal strings) is refused rather than rounded
(:class:`hyperdjango.canonical.NotCanonical`).

**Keys.** :class:`Ed25519Key` is one key with its validity window
(``not_before`` / ``expires``) and, for a key of ours, its private seed;
:class:`SigningKeyring` signs with the current one and resolves any of them.
Keys of this platform are rows (:class:`JwsKey`, private seed in an
``EncryptedField``) per purpose: :func:`generate_key`, :func:`revoke_key`,
:func:`load_keyring` (the current key: the latest valid, unrevoked one),
:func:`published_keys` and :func:`revoked_kids` (what an identity document
publishes). ``hyper doctor security/jws_keys`` warns when a purpose's
current key is within :data:`ROTATION_WARN` of its end with no successor,
and fails when a purpose has keys but none valid now.
"""

import base64
import binascii
import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.canonical import jcs
from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.expressions import Count, Max
from hyperdjango.fields import EncryptedField, create_field
from hyperdjango.immortal import immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects

__all__ = [
    "ALG",
    "Ed25519Key",
    "JwsKey",
    "JwsRefusal",
    "JwsRefused",
    "SigningKeyring",
    "VerifiedJws",
    "b64url_decode",
    "b64url_encode",
    "generate_key",
    "load_keyring",
    "published_keys",
    "revoke_key",
    "revoked_kids",
    "verify",
]

_THIS = sys.modules[__name__]

ALG = "EdDSA"
"""The one algorithm a token may name."""

JWS_MAX_BYTES = "JWS_MAX_BYTES"
"""The setting: the longest token (or detached payload) verification reads."""

register_setting(
    SettingDefinition(
        name=JWS_MAX_BYTES,
        type=int,
        default=256 * 1024,
        min_value=256,
        max_value=16 * 1024 * 1024,
        description="the longest JWS (or detached payload) verification reads, "
        "in bytes",
    )
)

KID_MAX = 128
"""The longest key id a header may carry."""

PURPOSE_MAX = 40
"""The longest purpose a platform key is filed under."""

ROTATION_WARN = timedelta(days=14)
"""How near its end a purpose's current key may come with no successor
before ``hyper doctor`` warns."""

_SIGNATURE_BYTES = 64
_KEY_BYTES = 32
_B64URL = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")

#: Header names RFC 7515 registers — never a ``crit`` extension.
_REGISTERED = frozenset(
    {"alg", "jku", "jwk", "kid", "x5u", "x5c", "x5t", "x5t#S256", "typ", "cty", "crit"}
)


class JwsRefusal(Enum):
    """Why a token (or a signing) was refused."""

    TOO_LARGE = "too_large"
    MALFORMED = "malformed"
    ALGORITHM = "algorithm"
    UNKNOWN_KEY = "unknown_key"
    KEY_NOT_VALID = "key_not_valid"
    CRITICAL = "critical"
    DETACHED = "detached"
    SIGNATURE = "signature"


class JwsRefused(ValueError):
    """A token that does not verify, or a key that may not sign now —
    ``reason`` says which rule, the message the detail."""

    def __init__(self, reason: JwsRefusal, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason


register_exception_status(JwsRefused, 400, safe_detail=True)


# ── base64url ────────────────────────────────────────────────────────────────


def b64url_encode(data: bytes) -> str:
    """``data`` as base64url with no padding (RFC 7515 §2)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Strict base64url: the alphabet only, no padding, and canonical (the
    unused trailing bits zero) — one byte string has one spelling, so a
    token re-spelled by a relay is refused rather than read."""
    raw = text.encode("ascii", errors="replace")
    if not set(raw) <= _B64URL or len(raw) % 4 == 1:
        raise JwsRefused(JwsRefusal.MALFORMED, "not base64url")
    try:
        data = base64.urlsafe_b64decode(raw + b"=" * (-len(raw) % 4))
    except binascii.Error:
        raise JwsRefused(JwsRefusal.MALFORMED, "not base64url") from None
    if b64url_encode(data) != text:
        raise JwsRefused(JwsRefusal.MALFORMED, "not canonical base64url")
    return data


# ── Keys ─────────────────────────────────────────────────────────────────────


def _epoch(at: datetime) -> int:
    return int(at.timestamp())


def _aware(at: datetime, what: str) -> datetime:
    if at.tzinfo is None:
        raise ValueError(f"{what}: an aware instant")
    return at.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Ed25519Key:
    """One Ed25519 key: its id, public key, validity window and — a key of
    ours — its private seed."""

    kid: str
    public: bytes
    not_before: datetime
    expires: datetime
    private: bytes | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not 0 < len(self.kid) <= KID_MAX or not self.kid.isprintable():
            raise ValueError(f"a key id is 1 to {KID_MAX} printable characters")
        if len(self.public) != _KEY_BYTES:
            raise ValueError("an Ed25519 public key is 32 bytes")
        if self.private is not None and len(self.private) != _KEY_BYTES:
            raise ValueError("an Ed25519 private seed is 32 bytes")
        if _aware(self.expires, "expires") <= _aware(self.not_before, "not_before"):
            raise ValueError("a key's window ends after it begins")

    def valid_at(self, at: datetime) -> bool:
        return self.not_before <= at < self.expires

    def public_only(self) -> Ed25519Key:
        return Ed25519Key(self.kid, self.public, self.not_before, self.expires)

    def jwk(self) -> dict[str, JSONValue]:
        """The public key as a JWK (RFC 8037), its window as NumericDates."""
        return {
            "kid": self.kid,
            "kty": "OKP",
            "crv": "Ed25519",
            "x": b64url_encode(self.public),
            "use": "sig",
            "nbf": _epoch(self.not_before),
            "exp": _epoch(self.expires),
        }

    @classmethod
    def from_jwk(cls, doc: Mapping[str, JSONValue]) -> Ed25519Key:
        """A published public key, read strictly (refused by name)."""
        kid, x, nbf, exp = doc.get("kid"), doc.get("x"), doc.get("nbf"), doc.get("exp")
        if (
            doc.get("kty") != "OKP"
            or doc.get("crv") != "Ed25519"
            or doc.get("use", "sig") != "sig"
            or not isinstance(kid, str)
            or not isinstance(x, str)
            or not isinstance(nbf, int)
            or not isinstance(exp, int)
            or isinstance(nbf, bool)
            or isinstance(exp, bool)
        ):
            raise JwsRefused(JwsRefusal.MALFORMED, "not an Ed25519 signing JWK")
        try:
            return cls(
                kid,
                b64url_decode(x),
                datetime.fromtimestamp(nbf, UTC),
                datetime.fromtimestamp(exp, UTC),
            )
        except (ValueError, OverflowError, OSError) as exc:
            raise JwsRefused(JwsRefusal.MALFORMED, f"JWK: {exc}") from None

    @classmethod
    def generate(cls, kid: str, not_before: datetime, expires: datetime) -> Ed25519Key:
        """A fresh key pair (OpenSSL's generator)."""
        private = Ed25519PrivateKey.generate()
        return cls(
            kid,
            private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
            _aware(not_before, "not_before"),
            _aware(expires, "expires"),
            private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()),
        )


type KeyResolver = Callable[[str], Ed25519Key | None]
"""A token's ``kid`` → the key it names, or None when unknown."""


@dataclass(frozen=True, slots=True)
class VerifiedJws:
    """A token that verified: its header, its payload and the key's id."""

    header: Mapping[str, JSONValue]
    payload: bytes
    kid: str

    def json(self) -> JSONValue:
        """The payload as JSON, read strictly (a repeated name, a non-finite
        number or anything but one JSON text refused)."""
        return strict_json(self.payload, "payload")


def _refuse_constant(name: str) -> JSONValue:
    raise JwsRefused(JwsRefusal.MALFORMED, f"a non-finite number ({name})")


JSON_INT_MAX_DIGITS = 20
"""The longest integer a strict reader takes: every integer a signed document
carries is an i64 (a seq, a count, an instant), 19 digits and a sign. A
longer one is refused by name before ``int()`` meets CPython's 4300-digit
limit (a bare ``ValueError``)."""


def _strict_int(text: str) -> int:
    if len(text.lstrip("-")) > JSON_INT_MAX_DIGITS:
        raise JwsRefused(
            JwsRefusal.MALFORMED,
            f"an integer of more than {JSON_INT_MAX_DIGITS} digits",
        )
    return int(text)


def _strict_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise JwsRefused(
            JwsRefusal.MALFORMED, "a number that overflows to a non-finite value"
        )
    return value


def _unique_pairs(pairs: list[tuple[str, JSONValue]]) -> dict[str, JSONValue]:
    found: dict[str, JSONValue] = {}
    for key, value in pairs:
        if key in found:
            raise JwsRefused(JwsRefusal.MALFORMED, f"a repeated member {key!r}")
        found[key] = value
    return found


def strict_json(raw: bytes, what: str) -> JSONValue:
    """``raw`` as one JSON text, read strictly: UTF-8, a repeated member, a
    non-finite number (a ``NaN``/``Infinity`` token or a literal that
    overflows, ``1e999``) or an integer past :data:`JSON_INT_MAX_DIGITS`
    refused (:class:`JwsRefused`, MALFORMED) — never another exception."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_pairs,
            parse_constant=_refuse_constant,
            parse_int=_strict_int,
            parse_float=_strict_float,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise JwsRefused(JwsRefusal.MALFORMED, f"{what}: not JSON ({exc})") from None


@dataclass(frozen=True, slots=True)
class SigningKeyring:
    """Our keys for one purpose: ``current`` signs, every one resolves."""

    keys: tuple[Ed25519Key, ...]
    current: str

    def __post_init__(self) -> None:
        kids = [k.kid for k in self.keys]
        if len(set(kids)) != len(kids):
            raise ValueError("a keyring names each key once")
        held = self.resolve(self.current)
        if held is None or held.private is None:
            raise ValueError(f"the current key {self.current!r} is not a key of ours")

    def resolve(self, kid: str) -> Ed25519Key | None:
        for key in self.keys:
            if key.kid == kid:
                return key
        return None

    def sign(
        self,
        payload: bytes,
        *,
        at: datetime,
        headers: Mapping[str, JSONValue] | None = None,
        crit: Sequence[str] = (),
        detached: bool = False,
    ) -> str:
        """``payload`` signed by the current key (valid at ``at``, else
        refused): a compact token, or a detached one (payload left out)."""
        key = self.resolve(self.current)
        if key is None or key.private is None:
            raise ValueError("no current key")
        if not key.valid_at(_aware(at, "at")):
            raise JwsRefused(
                JwsRefusal.KEY_NOT_VALID,
                f"key {key.kid!r} is not valid at {at.isoformat()}; rotate",
            )
        header: dict[str, JSONValue] = dict(headers or {})
        for name in ("alg", "kid", "crit"):
            if name in header:
                raise ValueError(f"the signer sets {name!r}")
        header["alg"] = ALG
        header["kid"] = key.kid
        if crit:
            for name in crit:
                if name in _REGISTERED or name not in header:
                    raise ValueError(
                        f"crit names {name!r}: an extension header present"
                    )
            header["crit"] = list(crit)
        protected = b64url_encode(jcs(header))
        body = b64url_encode(payload)
        signing_input = f"{protected}.{body}".encode("ascii")
        signature = Ed25519PrivateKey.from_private_bytes(key.private).sign(
            signing_input
        )
        shown = "" if detached else body
        return f"{protected}.{shown}.{b64url_encode(signature)}"


def verify(
    token: str,
    resolver: KeyResolver,
    *,
    at: datetime,
    payload: bytes | None = None,
    understood: frozenset[str] = frozenset(),
) -> VerifiedJws:
    """``token`` verified at ``at`` against the key its ``kid`` resolves to
    (module docstring: every refusal by name). ``payload`` for a detached
    token; ``understood`` the ``crit`` extensions the caller processes."""
    limit = int(get_setting(JWS_MAX_BYTES))
    if len(token) > limit or (payload is not None and len(payload) > limit):
        raise JwsRefused(JwsRefusal.TOO_LARGE, f"longer than {limit} bytes")
    parts = token.split(".")
    if len(parts) != 3:
        raise JwsRefused(JwsRefusal.MALFORMED, "not three parts")
    protected, body, signature_text = parts
    header_json = strict_json(b64url_decode(protected), "header")
    if not isinstance(header_json, dict):
        raise JwsRefused(JwsRefusal.MALFORMED, "the header is not an object")
    header: dict[str, JSONValue] = header_json
    if header.get("alg") != ALG:
        raise JwsRefused(
            JwsRefusal.ALGORITHM, f"alg {header.get('alg')!r} is not {ALG}"
        )
    kid = header.get("kid")
    if not isinstance(kid, str) or not 0 < len(kid) <= KID_MAX:
        raise JwsRefused(JwsRefusal.MALFORMED, "no kid")
    if "b64" in header:
        raise JwsRefused(JwsRefusal.CRITICAL, "unencoded payloads (b64) are refused")
    crit = header.get("crit")
    if crit is not None:
        if not isinstance(crit, list) or not crit:
            raise JwsRefused(JwsRefusal.CRITICAL, "crit is a non-empty list")
        for name in crit:
            if (
                not isinstance(name, str)
                or name in _REGISTERED
                or name not in header
                or name not in understood
            ):
                raise JwsRefused(JwsRefusal.CRITICAL, f"crit names {name!r}")
    if body == "":
        if payload is None:
            raise JwsRefused(JwsRefusal.DETACHED, "a detached token needs its payload")
        signed_body = b64url_encode(payload)
        content = payload
    else:
        if payload is not None:
            raise JwsRefused(JwsRefusal.DETACHED, "the token carries its payload")
        content = b64url_decode(body)
        signed_body = body
    signature = b64url_decode(signature_text)
    if len(signature) != _SIGNATURE_BYTES:
        raise JwsRefused(JwsRefusal.SIGNATURE, "an Ed25519 signature is 64 bytes")
    key = resolver(kid)
    if key is None:
        raise JwsRefused(JwsRefusal.UNKNOWN_KEY, f"no key {kid!r}")
    if not key.valid_at(_aware(at, "at")):
        raise JwsRefused(
            JwsRefusal.KEY_NOT_VALID, f"key {kid!r} is not valid at {at.isoformat()}"
        )
    try:
        Ed25519PublicKey.from_public_bytes(key.public).verify(
            signature, f"{protected}.{signed_body}".encode("ascii")
        )
    except InvalidSignature:
        raise JwsRefused(
            JwsRefusal.SIGNATURE, "the signature does not verify"
        ) from None
    return VerifiedJws(header, content, kid)


# ── Our keys, as rows ────────────────────────────────────────────────────────


class JwsKey(TimestampMixin, Model):
    """One signing key of this platform for one ``purpose`` (``irx`` — a
    router's identity): its public key, its private seed held encrypted
    (``EncryptedField``, the ``SECRET_KEY`` ring), its window and, once
    revoked, when and why. Written only by this module's verbs."""

    class Meta:
        table = "hyper_jws_keys"
        write_authority = "hyperdjango.jws"
        unique_together = [("purpose", "kid")]

    id: int = Field(primary_key=True, auto=True)
    purpose: str = Field(max_length=PURPOSE_MAX)
    kid: str = Field(max_length=KID_MAX)
    public_key: str = Field(max_length=64)
    private_key: str = create_field(EncryptedField(), exclude=True)
    not_before: datetime = Field()
    expires: datetime = Field()
    revoked_at: datetime | None = Field(default=None)
    revoked_reason: str = Field(default="", max_length=200)

    def key(self) -> Ed25519Key:
        return Ed25519Key(
            self.kid,
            b64url_decode(self.public_key),
            self.not_before,
            self.expires,
            b64url_decode(self.private_key),
        )


def _purpose(purpose: str) -> str:
    if not 0 < len(purpose) <= PURPOSE_MAX or not purpose.isascii():
        raise ValueError(f"a purpose is 1 to {PURPOSE_MAX} ASCII characters")
    return purpose


async def generate_key(
    purpose: str,
    kid: str,
    *,
    not_before: datetime,
    expires: datetime,
    db: Database,
) -> Ed25519Key:
    """A new key pair for ``purpose``, stored (its seed encrypted) and
    returned. A successor is generated ahead of its ``not_before`` (publish
    it at least a week before it becomes current)."""
    key = Ed25519Key.generate(kid, not_before, expires)
    await (
        authority_objects(JwsKey, _THIS)
        .using(db)
        .bulk_create(
            [
                JwsKey(
                    purpose=_purpose(purpose),
                    kid=key.kid,
                    public_key=b64url_encode(key.public),
                    private_key=b64url_encode(key.private or b""),
                    not_before=key.not_before,
                    expires=key.expires,
                )
            ]
        )
    )
    return key


async def revoke_key(purpose: str, kid: str, *, reason: str, db: Database) -> bool:
    """Revoke ``purpose``'s key ``kid`` now: never current again, listed as
    revoked. Whether a key was revoked (an unknown or already revoked kid:
    False)."""
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    done = await (
        authority_objects(JwsKey, _THIS)
        .using(db)
        .filter(purpose=_purpose(purpose), kid=kid, revoked_at__isnull=True)
        .update(revoked_at=now, revoked_reason=reason[:200])
    )
    return bool(done)


@dataclass(frozen=True, slots=True)
class _HeldKey:
    """One of a purpose's keys as the keyring holds it: its row's window and
    revocation, and the key itself (its seed decrypted once)."""

    row_id: int
    kid: str
    not_before: datetime
    expires: datetime
    revoked: bool
    key: Ed25519Key


KEYRINGS_CAPACITY = 256
"""Keyring snapshots the process keeps, per database: one per purpose per
change of its keys (a key generated or revoked) — weeks apart."""

_KEYRINGS: BuildOnceCache[tuple[str, int, int, int], tuple[_HeldKey, ...]] = immortal(
    BuildOnceCache("jws.keyrings", KEYRINGS_CAPACITY)
)
"""A purpose's keys by ``(purpose, count, highest id, revoked count)`` — a
fingerprint that changes exactly when a key is generated or revoked (keys are
never deleted, and a revocation is set once), so a snapshot is never stale.
Signing on a request path (a receipt, a cancel, the identity document) then
costs one aggregate read, never a load and decryption of every key row."""


async def _held(purpose: str, db: Database) -> tuple[_HeldKey, ...]:
    """``purpose``'s keys, ordered by window then id — from the snapshot for
    its current fingerprint, built (and decrypted) once per change."""
    name = _purpose(purpose)
    shape = await (
        JwsKey.objects.using(db)
        .filter(purpose=name)
        .aggregate(n=Count("id"), top=Max("id"), revoked=Count("revoked_at"))
    )
    fingerprint = (
        name,
        int(shape["n"] or 0),
        int(shape["top"] or 0),
        int(shape["revoked"] or 0),
    )
    shelf = _KEYRINGS.on(db)
    found = shelf.get(fingerprint)
    if found is not None:
        return found
    built = tuple(
        _HeldKey(
            r.id, r.kid, r.not_before, r.expires, r.revoked_at is not None, r.key()
        )
        for r in await JwsKey.objects.using(db)
        .filter(purpose=name)
        .order_by("not_before", "id")
        .all()
    )
    return shelf.put(fingerprint, built)


def _current(held: Sequence[_HeldKey], at: datetime) -> _HeldKey | None:
    valid = [h for h in held if not h.revoked and h.not_before <= at < h.expires]
    return max(valid, key=lambda h: (h.not_before, h.row_id)) if valid else None


def current_of(rows: Sequence[JwsKey], at: datetime) -> JwsKey | None:
    """The key that signs at ``at``: the unrevoked one valid then with the
    latest ``not_before``."""
    valid = [r for r in rows if r.revoked_at is None and r.not_before <= at < r.expires]
    return max(valid, key=lambda r: (r.not_before, r.id)) if valid else None


async def load_keyring(purpose: str, at: datetime, db: Database) -> SigningKeyring:
    """``purpose``'s keyring at ``at``: every unrevoked key, the current one
    signing. Refused when none is valid then."""
    held = await _held(purpose, db)
    current = _current(held, at)
    if current is None:
        raise LookupError(f"no {purpose} signing key is valid at {at.isoformat()}")
    return SigningKeyring(tuple(h.key for h in held if not h.revoked), current.kid)


async def published_keys(purpose: str, at: datetime, db: Database) -> list[Ed25519Key]:
    """The public keys ``purpose`` publishes at ``at``: every unrevoked key
    not yet expired (a successor before its window opens included)."""
    return [
        h.key.public_only()
        for h in await _held(purpose, db)
        if not h.revoked and h.expires > at
    ]


async def revoked_kids(purpose: str, db: Database) -> list[str]:
    """The key ids ``purpose`` lists as revoked."""
    return [h.kid for h in await _held(purpose, db) if h.revoked]
