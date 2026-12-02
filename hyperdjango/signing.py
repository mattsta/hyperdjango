"""
Token signing engine — HMAC-signed tokens with key rotation and XOR obfuscation.

Two token types for distributed web applications:

1. **Reference tokens** (type='r'): Signed opaque references for DB lookups.
   Use for session IDs and API key references. Any server can reject forgeries
   without touching the database.

2. **Data tokens** (type='d'): Signed + encoded key-value data, stateless.
   Use for email verification links, CSRF tokens, short-lived auth data.
   Any server can verify + decode without DB.

Both types support:
- Rolling key rotation (encode with newest key, decode tries all)
- XOR payload obfuscation (data not visible in token)
- Self-describing format (version + type prefix)

Security hardening (defense-in-depth):
- Per-token random salt (default 8 bytes) — kills determinism, blocks
  known-plaintext attacks against the XOR stream
- Salt-derived XOR mask — unique per token, recovering one reveals nothing
  about any other token
- Randomized JSON key ordering — breaks structural correlation across data tokens
- Optional payload padding — hides exact payload size in fixed-size buckets

Token format:
    {version_char}{type_char}{base62(xor(salt + payload + padding))}.{base62(hmac_signature)}

Usage:
    from hyperdjango.signing import TokenEngine, SigningKey

    engine = TokenEngine(keys=[
        SigningKey(secret="app-key-2026-q2", version=2),  # newest, signs
        SigningKey(secret="app-key-2026-q1", version=1),  # still accepted
    ])

    # Signed reference (for session/API key DB lookups)
    token = engine.encode_ref("sess_abc123def456")
    ref = engine.decode_ref(token)  # "sess_abc123def456" or None

    # Signed data (stateless, no DB needed)
    token = engine.encode_data({"user_id": 42, "role": "admin"}, ttl_seconds=3600)
    data = engine.decode_data(token)  # {"user_id": 42, "role": "admin"} or None

Model mixins:
    from hyperdjango.signing import SignedSessionMixin, SignedAPIKeyMixin

    class Session(SignedSessionMixin, TimestampMixin, Model):
        class TokenConfig:
            keys = [SigningKey(secret="sess-2026-q2", version=1)]
        user_id: int = Field()

    class APIKey(SignedAPIKeyMixin, TimestampMixin, Model):
        class TokenConfig:
            keys = [SigningKey(secret="key-2026-q2", version=1)]
            key_display_prefix = "sk_myapp_"
        user_id: int = Field()
        name: str = Field(default="")
"""

import hmac
import json
import threading
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Final

# The native UTC clock: the same aware datetime, without libc's process-global
# calendar mutex. API key verification runs on every request that presents one.
from hyperdjango._hyperdjango_native import _time_realtime_ns
from hyperdjango._hyperdjango_native import _time_utc_datetime as _utc_now
from hyperdjango.conf import (
    SettingNotConfigured,
    get_setting,
    is_explicitly_set,
    secret_key_refusal,
)
from hyperdjango.immortal import (
    ProcessSlot,
    immortal,
    object_setattr,
    pin_class,
    pin_constants,
)
from hyperdjango.logging import logger
from hyperdjango.models import Field as _ModelField
from hyperdjango.models import Model as _Model
from hyperdjango.mrobind import bind_mro_successor
from hyperdjango.native import base_decode_bytes as _base62_decode_bytes
from hyperdjango.native import base_encode_bytes as _base62_encode_bytes
from hyperdjango.native import base_max_digits as _BASE_MAX_DIGITS
from hyperdjango.native import random_bytes as _token_bytes
from hyperdjango.native import xor_bytes as _native_xor_bytes
from hyperdjango.native._crypto import (
    hmac_sha256_bytes,
    hmac_sha256_bytes_truncated,
    hmac_sha256_hex,
    random_unit,
    sha256_hex,
    signing_key,
    token_urlsafe,
)
from hyperdjango.public_id import ALPHANUMERIC_CHARS, BaseEncoder

# ── Constants ──────────────────────────────────────────────────────────────

# The base62 encoder over this module's alphabet. The token path converts bytes
# directly through the native entry points below rather than through an integer,
# so nothing on a request reaches this; it is the object form of the same
# alphabet, kept because it is the module's published encoder.
_BASE62: Final[BaseEncoder] = BaseEncoder(ALPHANUMERIC_CHARS)

# Version chars: base62 digits (0-9, a-z, A-Z) → versions 0-61
_VERSION_CHARS: Final[str] = ALPHANUMERIC_CHARS

# Token type markers
_TYPE_REF: Final[str] = "r"
_TYPE_DATA: Final[str] = "d"
_VALID_TYPES: Final[frozenset[str]] = frozenset({_TYPE_REF, _TYPE_DATA})

# Separator between payload and signature
_SEP: Final[str] = "."

# The one ceiling this format has, restated in each unit a caller meets it in.
#
# The converter underneath `_bytes_to_base62` writes at most `_BASE_MAX_DIGITS`
# base-62 digits and refuses a value that needs more — the extension publishes
# that number rather than this module keeping a copy of it. Everything below is
# that ceiling in another unit, so there is no second ceiling to drift from it.
#
# The widest value it will write has this many bits. The exponentiation is
# exact on purpose: these numbers ARE a boundary, and a float logarithm decides
# a boundary by rounding. It is one pow, at import.
_MAX_BASE62_VALUE_BITS: Final[int] = (62**_BASE_MAX_DIGITS).bit_length() - 1

# The widest arbitrary byte string it will write: N bytes is a value below
# 2**(8N), so every N-byte string fits exactly when 8N is within the bits above.
_MAX_BASE62_BYTES: Final[int] = _MAX_BASE62_VALUE_BITS // 8

# The widest blob `_encode` may hand `_bytes_to_base62`, which prepends a 0x01
# sentinel: that costs the value one BIT, not one byte, so at this width it is
# the same number of bytes — and saying so is what keeps the two derivations
# from being mistaken for one.
_MAX_OBFUSCATED_BYTES: Final[int] = (_MAX_BASE62_VALUE_BITS - 1) // 8

# Everything else a token appends comes out of that budget — the salt `_encode`
# prepends, the length prefix and random tail `_pad_to_bucket` adds, and zlib's
# expansion of an incompressible payload. Each engine subtracts its own in
# `__post_init__`, so the refusal a caller gets names a number that is true for
# THAT engine and is raised here, by this module, before the converter is
# reached — the converter's refusal is about digits in an alphabet, which says
# nothing to someone who handed in a dict.

# Upper bound on a whole token / its base62 signature, checked BEFORE the
# O(N²) base62 decode that runs pre-HMAC. The widest payload any engine can
# mint is `_MAX_OBFUSCATED_BYTES`, which is `_BASE_MAX_DIGITS` characters, plus
# a version char, a type char, the separator and a signature of at most
# `_MAX_SIG_CHARS`; 8192 clears that with room to spare and still never lets an
# attacker feed a huge string into the decoder unauthenticated.
_MAX_TOKEN_CHARS: Final[int] = 8192
_MAX_SIG_CHARS: Final[int] = 64

# Default salt size (8 bytes = 64 bits of randomness per token)
_DEFAULT_SALT_BYTES: Final[int] = 8

# XOR mask derivation domain separator
_XOR_DOMAIN: Final[str] = "hyper-xor-v"

# Padding bucket sizes — payload padded to nearest bucket boundary
# Chosen to cover common token sizes with reasonable granularity
_PAD_BUCKETS: Final[tuple[int, ...]] = (16, 32, 64, 128, 256, 512, 1024, 2048, 4096)

# The base62 alphabet the token format is written in, under the name the two
# byte encoders below pass to the native converter.
_BASE62_ALPHABET: Final[str] = ALPHANUMERIC_CHARS

# Nanoseconds per second: a data token's `_exp` is whole epoch seconds of the
# platform clock (`_time_realtime_ns`, which a test that moves the clock moves).
_NS_PER_SECOND: Final[int] = 1_000_000_000

# Everything above that a token reads, pinned: these live for the process, and
# an ordinary module-level object read per request carries a reference count
# every thread writes. `_BASE62_ALPHABET` matters most — it is passed to the
# converter twice on every token, on encode and again on decode.
pin_constants(
    globals(),
    (
        "_BASE62",
        "_VERSION_CHARS",
        "_VALID_TYPES",
        "_PAD_BUCKETS",
        "_BASE62_ALPHABET",
        "_NS_PER_SECOND",
    ),
)

# ── Base62 byte encoding ──────────────────────────────────────────────────
#
# Base62 reads bytes as a big-endian magnitude, and a magnitude has no leading
# zero bytes: 0x00 is the same number as nothing at all. XOR output routinely
# starts with one, so a token needs a byte-exact roundtrip that the magnitude
# alone does not give.
#
# Fix: prepend a 0x01 sentinel. The value then always has a leading 1-bit, so
# the minimal-form magnitude the decoder answers with is exactly as long as the
# sentinel plus the original bytes, and stripping the sentinel recovers them.


# The alphabet's zero digit. A canonical (minimal-form) base62 string never
# starts with it, which is what makes the leading-digit test in
# _base62_to_bytes an exact canonicality check.
_BASE62_ZERO: Final[str] = ALPHANUMERIC_CHARS[0]


def _bytes_to_base62(data: bytes) -> str:
    """Encode arbitrary bytes to base62, preserving leading zeros.

    The 0x01 sentinel gives the value a leading 1-bit, so the minimal-form
    magnitude the decoder recovers is the exact original length.

    The bytes go to the converter as bytes. They used to be read into a Python
    integer first, with ``int.from_bytes`` — a classmethod reached by name on
    the ``int`` type, so every call walked a type dictionary and allocated a
    bound method to convert a value the native side then took apart again.
    Measured across twenty-four threads that line ran BACKWARDS, and a token
    pays it twice.
    """
    return _base62_encode_bytes(b"\x01" + data, _BASE62_ALPHABET)


def _base62_to_bytes(code: str) -> bytes:
    """Decode base62 back to bytes, stripping the 0x01 sentinel.

    The converter answers in minimal big-endian form, which is what the
    sentinel makes exact: the same bytes the integer round trip produced at the
    length its bit count implied, without the integer.
    """
    raw = _base62_decode_bytes(code, _BASE62_ALPHABET)
    # Strip the 0x01 sentinel
    if not raw or raw[0] != 0x01:
        raise ValueError("Invalid base62 bytes (missing sentinel)")
    # Reject NON-CANONICAL encodings. base62 ignores leading "0" digits, so
    # "0"*k + code decodes to the same integer/bytes — distinct token STRINGS
    # that authenticate identically (token malleability). Every authenticated
    # value must have exactly one string form, or string-keyed caches and
    # revocation lists stop holding.
    #
    # A single leading-digit test decides that, exactly. The converter refuses
    # the empty string and raises on any byte outside the alphabet, so reaching
    # here means `code` is a non-empty run of base62 digits read positionally.
    # Among those, the ones whose first digit is not "0" are in bijection with
    # the values they denote: n digits with a nonzero lead always evaluate into
    # [62**(n-1), 62**n), so a value admits exactly one such length and, at that
    # length, exactly one digit string — which is the minimal form the encoder
    # emits. So `_bytes_to_base62(result) == code` and `code[0] != "0"` accept
    # and reject precisely the same strings. (The one value whose canonical form
    # does start with "0" is zero itself, written "0"; it carries no sentinel
    # byte and is already refused above, so it never reaches this test.)
    #
    # Testing the digit instead of re-encoding matters: the encoder is
    # big-integer arithmetic over the whole payload, and _decode calls this
    # twice per token, so the re-encode was two full encodes on every signed
    # cookie and every API key the platform verifies.
    if code[0] == _BASE62_ZERO:
        raise ValueError("Non-canonical base62 encoding")
    return raw[1:]


# ── Core types ─────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class SigningKey:
    """A versioned HMAC signing key.

    Keys are ordered newest-first in TokenEngine.keys. The newest key
    (index 0) is used for signing new tokens. All keys are tried during
    verification to support graceful key rotation.

    Args:
        secret: HMAC-SHA256 secret string. Should be cryptographically
            random, at least 32 characters.
        version: Key version (0-61). Encoded as a single base62 character
            in the token prefix for O(1) key lookup on decode.
    """

    secret: str
    version: int

    def __init__(self, secret: str, version: int) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, so the generated constructor reached ``object.__setattr__``
        through a closure cell once per field; the same ``__post_init__``
        validation runs at the end.
        """
        object_setattr(self, "secret", secret)
        object_setattr(self, "version", version)
        self.__post_init__()

    def __post_init__(self) -> None:
        if not self.secret:
            raise ValueError("SigningKey.secret must not be empty")
        if not 0 <= self.version <= 61:
            raise ValueError(f"SigningKey.version must be 0-61, got {self.version}")


# ── Signing keys from the deployment's secrets ─────────────────────────────
#
# A signing key written into a service's source (or a site-config default) is
# held by every reader of the repository, and a key version written as a
# literal makes rotation a code edit in every service that wrote it. So the
# platform's signers name no secret. Each family of signed values — API keys,
# session cookies — reads its own list setting (newest first), else
# SECRET_KEY, and derives one key per secret bound to a label of its own and a
# context (a model's table, the cookie): one secret never signs two families'
# values alike, and rotating is prepending a secret to the list.


@dataclass(frozen=True, slots=True)
class SecretFamily:
    """One family of values the deployment signs, and where its secrets live.

    ``setting`` is the list setting that names the family's secrets, newest
    first; ``label`` binds every key derived for the family, so a key derived
    here never equals one derived from the same secret for another purpose;
    ``purpose`` is how the refusals name what is being signed; ``listed``
    reads the setting (a literal ``get_setting`` call per family, so the
    settings gate sees each list setting read where it is declared).
    """

    setting: str
    label: str
    purpose: str
    listed: Callable[[], list[str]]


#: The secrets signed API keys (SignedAPIKeyMixin models) derive from.
API_KEY_SECRETS: Final[SecretFamily] = SecretFamily(
    setting="API_KEY_SECRETS",
    label="hyperdjango.api_key.v1",
    purpose="signed API keys",
    listed=lambda: get_setting("API_KEY_SECRETS"),
)

#: The secrets session cookies and session auth hashes derive from.
SESSION_SECRETS: Final[SecretFamily] = SecretFamily(
    setting="SESSION_SIGNING_KEYS",
    label="hyperdjango.session.v1",
    purpose="session cookies",
    listed=lambda: get_setting("SESSION_SIGNING_KEYS"),
)

#: The secret HyperAdmin's session cookie, form tokens and session auth hash
#: derive from: ``ADMIN_SECRET`` when it is configured, else SECRET_KEY. Its
#: registered default is a per-process random value — reading that would sign
#: every admin session with a key no other process or restart shares.
ADMIN_SECRETS: Final[SecretFamily] = SecretFamily(
    setting="ADMIN_SECRET",
    label="hyperdjango.admin.v1",
    purpose="admin sessions",
    listed=lambda: (
        [str(get_setting("ADMIN_SECRET"))] if is_explicitly_set("ADMIN_SECRET") else []
    ),
)

#: Per family, the per-process secret a DEBUG process with no configured
#: secret derives from, minted once; values signed under it do not survive a
#: restart. Keyed by the family's setting name.
_ephemeral_secrets: dict[str, str] = {}
_EPHEMERAL_SECRET_LOCK: Final[threading.Lock] = threading.Lock()


def deployment_secrets(family: SecretFamily) -> list[str]:
    """The secrets ``family`` derives its keys from, newest first.

    The family's setting when it lists any, else SECRET_KEY. Outside DEBUG a
    missing secret, or any listed one that is not a usable signing key (the
    platform's one rule, :func:`~hyperdjango.conf.secret_key_refusal`), is
    refused by the name of the setting that holds it. A DEBUG process with
    none signs with a per-process secret and says so once.
    """
    listed = [s for s in family.listed() if s]
    configured = listed
    if not configured:
        secret_key = get_setting("SECRET_KEY")
        if secret_key:
            configured = [secret_key]
    if bool(get_setting("DEBUG")):
        if configured:
            return configured
        with _EPHEMERAL_SECRET_LOCK:
            ephemeral = _ephemeral_secrets.get(family.setting)
            if ephemeral is None:
                ephemeral = immortal(token_urlsafe(32))
                _ephemeral_secrets[family.setting] = ephemeral
                logger.warning(
                    "{purpose} are signed with a per-process secret: set "
                    "SECRET_KEY or {setting} so they survive a restart.",
                    purpose=family.purpose.capitalize(),
                    setting=family.setting,
                )
            return [ephemeral]
    if not configured:
        # Said so whoever meets it can act on it without reading the source:
        # which variable to export, how to rotate, and the switch that lets a
        # local checkout run without one.
        raise SettingNotConfigured(
            f"{family.purpose.capitalize()} need a secret and DEBUG is off: "
            f"export HYPER_SECRET_KEY (or set SECRET_KEY in a .env entry or "
            f"the Django setting HYPERDJANGO_SECRET_KEY), or "
            f"HYPER_{family.setting} (comma-separated, newest first) to rotate. "
            f"For local development, HYPER_DEBUG=1 signs with a per-process "
            f"key instead. Refusing to sign with a key nobody configured."
        )
    for position, secret in enumerate(configured):
        refusal = secret_key_refusal(secret)
        if refusal is not None:
            source = f"{family.setting}[{position}]" if listed else "SECRET_KEY"
            variable = family.setting if listed else "SECRET_KEY"
            raise SettingNotConfigured(
                f"{source} is {refusal}; {family.purpose} derive their keys "
                f"from it and refuse to sign with a weak one. Replace it "
                f"(HYPER_{variable})."
            )
    return configured


def derive_secret(family: SecretFamily, secret: str, context: str) -> str:
    """The key ``family`` derives from ``secret`` for ``context``, as hex.

    HMAC-SHA256 of the family's label and the context under the secret — an
    HKDF extract with the context as its info — through the platform's one
    HMAC helper.
    """
    return hmac_sha256_hex(signing_key(secret), f"{family.label}:{context}".encode())


def derive_signing_keys(family: SecretFamily, context: str) -> list[SigningKey]:
    """One :class:`SigningKey` per secret of ``family``, for ``context``.

    Newest first: the first signs, every one verifies. A key's version (the
    token's key selector) comes from the derived key itself, so it stays the
    same while its secret is listed wherever it sits in the list; two secrets
    that would share a version are refused by name.
    """
    keys: list[SigningKey] = []
    held: dict[int, int] = {}
    for position, secret in enumerate(deployment_secrets(family)):
        derived = derive_secret(family, secret, context)
        version = int(derived[:8], 16) % 62
        if version in held:
            raise SettingNotConfigured(
                f"{family.setting}[{held[version]}] and "
                f"{family.setting}[{position}] derive the same key version for "
                f"{context!r}; replace the newer one with another secret."
            )
        held[version] = position
        keys.append(SigningKey(secret=derived, version=version))
    return keys


def derived_token_engine(family: SecretFamily, context: str) -> TokenEngine:
    """A :class:`TokenEngine` over ``family``'s keys derived for ``context``
    (:func:`derive_signing_keys`) — the one way an application signs a
    stateless value of its own (a price lock, a one-time link) with the
    deployment's secrets: no key is written in the application, a rotation
    of the family's setting rotates it, and ``context`` keeps one secret from
    signing two purposes' values alike. Build it once per process (the
    engine pins itself)."""
    return TokenEngine(keys=derive_signing_keys(family, context))


@dataclass(frozen=True, slots=True)
class DerivedSigningKeys:
    """Signing keys described, not yet derived: ``family``'s secrets for
    ``context`` (:func:`derive_signing_keys`).

    What ``TokenConfig.keys`` holds for a model whose keys are the
    deployment's. The keys are derived the first time the model signs or
    reads a token -- once per process, pinned with the engine built over
    them -- so importing the model (a command module, a documentation gate,
    a migration) needs no secret; a deployment that configured none meets
    the refusal at first use, by name.
    """

    family: SecretFamily
    context: str

    def derive(self) -> list[SigningKey]:
        return derive_signing_keys(self.family, self.context)


def api_key_signing_keys(table_name: str) -> DerivedSigningKeys:
    """The signing keys of the API-key model stored in ``table_name``.

    For ``TokenConfig.keys`` of a ``SignedAPIKeyMixin`` model (and the user- and
    organization-owned mixins built on it): one key per secret in
    API_KEY_SECRETS (newest first), else SECRET_KEY, bound to the model's
    table, so one secret never signs two models' keys alike -- derived at the
    model's first use (:class:`DerivedSigningKeys`). Outside DEBUG a missing
    or weak secret is refused by name then.
    """
    return DerivedSigningKeys(API_KEY_SECRETS, table_name)


def admin_secret() -> str:
    """The secret HyperAdmin signs with: derived for the panel from the
    newest of :data:`ADMIN_SECRETS` (``ADMIN_SECRET``, else SECRET_KEY) — the
    same in every process and across restarts. Outside DEBUG a missing or
    weak secret is refused by name (:func:`deployment_secrets`); a DEBUG
    process with none signs with a per-process one and says so once."""
    return derive_secret(ADMIN_SECRETS, deployment_secrets(ADMIN_SECRETS)[0], "panel")


#: The context session cookies are derived under.
_SESSION_COOKIE_CONTEXT: Final[str] = "cookie"
#: The context session auth hashes are derived under.
_SESSION_AUTH_HASH_CONTEXT: Final[str] = "auth_hash"


def session_signing_keys() -> list[SigningKey]:
    """The keys session cookies are signed with, newest first.

    One per secret in SESSION_SIGNING_KEYS, else SECRET_KEY: the first signs
    every new cookie and every one still verifies, so a cookie issued before a
    rotation stays valid while its secret is listed. Outside DEBUG a missing
    or weak secret is refused by name; a DEBUG process with none signs with a
    per-process secret.
    """
    return derive_signing_keys(SESSION_SECRETS, _SESSION_COOKIE_CONTEXT)


def session_auth_hash_secrets() -> list[str]:
    """The secrets session auth hashes are keyed by, newest first.

    Derived from the same secrets as :func:`session_signing_keys` under their
    own context: the first keys every hash written from now on, and the rest
    still verify a hash written before a rotation, so rotating signs nobody
    out.
    """
    return [
        derive_secret(SESSION_SECRETS, secret, _SESSION_AUTH_HASH_CONTEXT)
        for secret in deployment_secrets(SESSION_SECRETS)
    ]


# ── XOR helpers ───────────────────────────────────────────��────────────────


def _xor_with_mask(data: bytes, mask: bytes) -> bytes:
    """XOR data with a repeating mask (Zig SIMD-accelerated).

    The mask repeats cyclically to cover the full data length.
    Uses native SIMD: 32 bytes/cycle for 32-byte masks (HMAC-SHA256),
    16 bytes/cycle for other sizes, scalar for tails.
    """
    if not data:
        return data
    return _native_xor_bytes(data, mask)


# ── Padding helpers ────────────────────────────────────────────────────────


def _pad_to_bucket(data: bytes) -> bytes:
    """Pad data with random bytes to the next bucket boundary.

    Hides exact payload size. The first 2 bytes encode the real payload
    length (big-endian), followed by the payload, then random padding
    to the bucket boundary.
    """
    payload_len = len(data)
    # Find smallest bucket that fits: 2 bytes length prefix + payload
    total_needed = 2 + payload_len
    target = total_needed
    for bucket in _PAD_BUCKETS:
        if bucket >= total_needed:
            target = bucket
            break
    else:
        # Larger than all buckets — round up to next 256
        target = ((total_needed + 255) // 256) * 256

    pad_len = target - total_needed
    return payload_len.to_bytes(2, "big") + data + _token_bytes(pad_len)


def _unpad_from_bucket(padded: bytes) -> bytes | None:
    """Strip padding, recovering the original payload."""
    if len(padded) < 2:
        return None
    # The two length bytes read by hand rather than through
    # ``int.from_bytes``: that is a classmethod reached by name on the ``int``
    # type, a type-dictionary walk and a bound-method allocation per call, and
    # this runs on the decode of every padded token.
    payload_len = (padded[0] << 8) | padded[1]
    if 2 + payload_len > len(padded):
        return None
    return padded[2 : 2 + payload_len]


def _max_padded_payload(limit: int) -> int:
    """The widest payload ``_pad_to_bucket`` still rounds to ``limit`` or fewer.

    Padding does not grow a payload by a fixed amount — it rounds the length
    prefix plus the payload up to the next bucket, which just past a boundary
    is nearly a doubling — so the answer is the largest bucket that fits, minus
    the two prefix bytes, read off the same table and the same rounding rule
    ``_pad_to_bucket`` applies.
    """
    widest = -1
    for bucket in _PAD_BUCKETS:
        if bucket <= limit:
            widest = bucket - 2
    if limit > _PAD_BUCKETS[-1]:
        # Past the last bucket the helper rounds up to a whole 256 bytes.
        widest = max(widest, (limit // 256) * 256 - 2)
    return widest


def _zlib_compress_bound(source_len: int) -> int:
    """zlib's own worst case for the output of ``zlib.compress``.

    Compression is not a guarantee of shrinkage: incompressible bytes come back
    as stored deflate blocks plus a header and a checksum, so a payload sized
    against the raw length alone can still reach the converter several bytes
    over its ceiling. This is zlib's own ``compressBound``, the bound it
    documents for exactly the deflate parameters ``zlib.compress`` uses, so a
    payload the engine admits is one the converter accepts whatever the bytes
    turn out to be.
    """
    return (
        source_len + (source_len >> 12) + (source_len >> 14) + (source_len >> 25) + 13
    )


# ── Derived per-key state ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class _KeyRecord:
    """Everything a key contributes to a token, computed once for the process.

    Every field here was recomputed on every encode and every decode. The
    secret was re-encoded to UTF-8 (an allocation per signature), the version
    character was re-indexed out of the alphabet, the XOR mask label was
    rebuilt from an f-string, and the static mask — an HMAC in its own right —
    came out of a ``functools.lru_cache``, which on a free-threaded build takes
    a critical section on the HIT as well as the miss and measured a quarter of
    the machine's control at width.

    A key is fixed when the engine is built, so all of it is derived there and
    pinned. What binds the set is the engine's key list: at most sixty-two
    versions, and an application builds one engine.
    """

    key: SigningKey
    #: The secret encoded once, which is what the HMAC helpers actually want.
    secret_bytes: bytes
    #: This key's version as its single base62 character in the token prefix.
    version_char: str
    #: The salt-free XOR mask, used to obfuscate and recover the salt itself.
    static_mask: bytes
    #: The domain-separated label the per-token mask is derived from: this
    #: prefix with the token's salt appended.
    mask_label: bytes

    def __init__(
        self,
        key: SigningKey,
        secret_bytes: bytes,
        version_char: str,
        static_mask: bytes,
        mask_label: bytes,
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, so the generated constructor reached ``object.__setattr__``
        through a closure cell once per field. The pinned module-level binding
        is the same function with no shared read in front of it.
        """
        object_setattr(self, "key", key)
        object_setattr(self, "secret_bytes", secret_bytes)
        object_setattr(self, "version_char", version_char)
        object_setattr(self, "static_mask", static_mask)
        object_setattr(self, "mask_label", mask_label)

    def sign(self, message: bytes, sig_bytes: int) -> bytes:
        """The truncated HMAC of ``message`` under this key."""
        return hmac_sha256_bytes_truncated(self.secret_bytes, message, sig_bytes)

    def verify(self, message: bytes, signature: bytes, sig_bytes: int) -> bool:
        """Constant-time check of ``signature`` over ``message``."""
        return hmac.compare_digest(self.sign(message, sig_bytes), signature)

    def token_mask(self, salt: bytes) -> bytes:
        """The per-token XOR mask for ``salt`` — the static mask when empty."""
        if not salt:
            return self.static_mask
        return hmac_sha256_bytes(self.secret_bytes, self.mask_label + salt)


def _build_key_record(key: SigningKey) -> _KeyRecord:
    """Derive and pin everything ``key`` contributes to a token."""
    secret_bytes = signing_key(key.secret)
    mask_label = f"{_XOR_DOMAIN}{key.version}".encode()
    record = _KeyRecord(
        key=key,
        secret_bytes=secret_bytes,
        version_char=_VERSION_CHARS[key.version],
        static_mask=hmac_sha256_bytes(secret_bytes, mask_label),
        mask_label=mask_label,
    )
    # A record and the bytes it holds are read on every token the process
    # signs or verifies, so each is pinned: an ordinary object read from a
    # shared engine carries a reference count every thread writes.
    immortal(record)
    immortal(record.key)
    immortal(record.key.secret)
    immortal(mask_label)
    immortal(record.static_mask)
    immortal(record.version_char)
    return record


# ── TokenEngine ────────────────────────────────────────────────────────────


def _require_str_keys(value: object) -> None:
    """Refuse a dict key that is not a str, at any depth.

    The token's JSON is decoded by ``json.loads``, which hands every key back
    as a str: ``{1: "a"}`` would decode as ``{"1": "a"}`` — a different value
    with nothing to say so. ``json.dumps`` coerces such a key rather than
    refusing it, so the refusal is made here, before the payload is written.
    """
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"a token's data key must be str, not {type(key).__name__}: "
                    "it would decode as its text"
                )
            _require_str_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _require_str_keys(item)


@dataclass(slots=True)
class TokenEngine:
    """Stateless token signing engine with key rotation and XOR obfuscation.

    Thread-safe: all mutable state is computed once in __post_init__.
    Compatible with Python 3.14t free-threading.

    Args:
        keys: Signing keys, newest first. Index 0 is used for encoding.
            All keys are tried during decoding for key rotation support.
        signature_bytes: HMAC truncation length (default 8 = 64 bits).
            Higher values increase security margin but lengthen tokens.
        salt_bytes: Random bytes prepended to each token payload (default 8).
            Makes every token unique even for identical inputs, and derives
            a per-token XOR mask so recovering one stream reveals nothing
            about others. Set to 0 to disable (deterministic tokens).
        pad_to_bucket: If True, pad payloads with random bytes to fixed-size
            buckets (16/32/64/128/256/512/1024/2048/4096). Hides exact
            payload size at the cost of longer tokens. Default False.
    """

    keys: list[SigningKey]
    signature_bytes: int = 8
    salt_bytes: int = _DEFAULT_SALT_BYTES
    pad_to_bucket: bool = False

    # Derived state (set in __post_init__)
    _records: tuple[_KeyRecord, ...] = field(init=False, repr=False)
    _record_by_version: dict[int, _KeyRecord] = field(init=False, repr=False)
    #: The newest key's record, held in its own slot rather than read out of
    #: `_records` per call: encoding is the per-request path.
    _encode_record: _KeyRecord = field(init=False, repr=False)
    #: The widest payload `_encode` can hand the base62 converter under THIS
    #: engine's salt and padding, and the widest JSON `encode_data` can carry
    #: once zlib has had its worst case at it. Both derive from the converter's
    #: own digit ceiling; see `_MAX_BASE62_BYTES`.
    _max_payload_bytes: int = field(init=False, repr=False)
    _max_data_bytes: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.keys:
            raise ValueError("TokenEngine requires at least one SigningKey")

        if not 0 <= self.salt_bytes <= 32:
            raise ValueError(f"salt_bytes must be 0-32, got {self.salt_bytes}")

        # Validate no duplicate versions
        versions_seen: set[int] = set()
        for key in self.keys:
            if key.version in versions_seen:
                raise ValueError(f"Duplicate SigningKey version: {key.version}")
            versions_seen.add(key.version)

        # Derive each key's fixed contribution once, newest first, and build
        # the version → record lookup decode uses. TokenEngine is a non-frozen
        # slots dataclass — assign the derived state directly to its slots.
        records = tuple(_build_key_record(key) for key in self.keys)
        self._records = records
        self._encode_record = records[0]
        self._record_by_version = {record.key.version: record for record in records}

        # This engine's share of the one ceiling. The converter takes at most
        # `_MAX_OBFUSCATED_BYTES` from `_encode`; the salt is prepended to every
        # token, and padding rounds what is left up to a bucket, so what a
        # caller may actually hand in is what remains after both.
        room = _MAX_OBFUSCATED_BYTES - self.salt_bytes
        self._max_payload_bytes = (
            _max_padded_payload(room) if self.pad_to_bucket else room
        )
        # And what `encode_data` may carry is what still fits after zlib has
        # EXPANDED it: the widest raw payload whose worst-case compressed form
        # is a payload this engine can encode. At most a dozen steps — the
        # bound grows by one byte per 4 KiB of source.
        widest_data = self._max_payload_bytes
        while _zlib_compress_bound(widest_data) > self._max_payload_bytes:
            widest_data -= 1
        self._max_data_bytes = widest_data
        # Both are read once per token, off a shared engine, and an ordinary
        # integer is an ordinary object: reading one writes a reference count
        # every thread in the process shares. Unpinned, the one comparison
        # `_encode` makes against this number took `token_encode_ref` from
        # 2.14 M/s to 646 K/s across twenty-four threads — the arithmetic is
        # free, the read of the operand was not. Two integers per engine, each
        # fixed for the life of the class it was derived from.
        immortal(self._max_payload_bytes)
        immortal(self._max_data_bytes)

        # An application builds one engine and every request that carries a
        # session cookie or an API key reaches it, so the engine and the state
        # it derived live for the process and are pinned. Calling a method on
        # an unpinned shared object writes that object's reference count on
        # every call — measured on the twin of this path, one such write held a
        # cache hit at 4.9 M/s where the same code against an object the
        # calling thread owned ran at 22 M/s. The set this pins is bounded by
        # the engine's key list (at most sixty-two versions) and by the number
        # of engines the process constructs.
        immortal(self)
        immortal(self.keys)
        immortal(records)
        immortal(self._record_by_version)

    @property
    def _key_by_version(self) -> dict[int, SigningKey]:
        """Version → key, the view of the derived records callers ask for."""
        return {
            version: record.key for version, record in self._record_by_version.items()
        }

    # ── Encode ─────────────────────────────────────────────────────────

    def encode_ref(self, reference: str) -> str:
        """Sign an opaque reference string for DB lookups.

        The reference is XOR-obfuscated so it's not visible in the token,
        then HMAC-signed so it can't be forged.

        Args:
            reference: The raw reference string (e.g., session ID, key ID).

        Returns:
            Signed token string: ``{version}{type}{payload}.{signature}``
        """
        if not isinstance(reference, str):
            raise TypeError(
                f"encode_ref takes a str reference, not {type(reference).__name__}"
            )
        payload = reference.encode("utf-8")
        return self._encode(_TYPE_REF, payload)

    def encode_data(
        self,
        data: dict[str, str | int | float | bool | None],
        *,
        ttl_seconds: int | None = None,
    ) -> str:
        """Encode and sign arbitrary data into a stateless token.

        The data is JSON-serialized, zlib-compressed, XOR-obfuscated,
        and HMAC-signed. Any server with the same keys can verify and
        decode without a database.

        Args:
            data: Key-value data to encode. Values must be JSON-serializable
                primitives (str, int, float, bool, None).
            ttl: Optional time-to-live in seconds. If set, an ``_exp``
                timestamp is injected and checked on decode.

        Returns:
            Signed token string.
        """
        # `_exp` is reserved for the TTL machinery. If a caller could smuggle it
        # in via `data`, a non-numeric value would crash decode_data's expiry
        # comparison (TypeError) and a numeric one would be silently stripped as
        # an expiry (data loss / spurious expiry). Reject it loudly at encode
        # time — use the `ttl=` parameter to set expiration.
        if "_exp" in data:
            raise ValueError(
                "'_exp' is a reserved field name; pass ttl= to set expiration "
                "instead of putting '_exp' in the data dict"
            )
        _require_str_keys(data)
        token_data = dict(data)
        if ttl_seconds is not None:
            # The platform clock (a test that moves it moves TTLs too), in
            # whole epoch seconds.
            token_data["_exp"] = _time_realtime_ns() // _NS_PER_SECOND + ttl_seconds

        # Randomize key order when salt is active — breaks structural
        # correlation across data tokens (observer can't match field
        # positions even if they know the schema)
        if self.salt_bytes > 0:
            keys_list = list(token_data.keys())
            # A uniform permutation from the thread's own generator: independent
            # uniform sort keys, never the process-wide Random.
            keys_list.sort(key=lambda _key: random_unit())
            token_data = {k: token_data[k] for k in keys_list}
            raw = json.dumps(token_data, separators=(",", ":")).encode("utf-8")
        else:
            raw = json.dumps(token_data, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )

        if len(raw) > self._max_data_bytes:
            raise ValueError(
                f"Data token payload too large: {len(raw)} bytes "
                f"(max {self._max_data_bytes} for salt_bytes={self.salt_bytes}, "
                f"pad_to_bucket={self.pad_to_bucket})"
            )

        compressed = zlib.compress(raw, level=6)
        return self._encode(_TYPE_DATA, compressed)

    def _encode(self, type_char: str, payload: bytes) -> str:
        """Internal: salt, pad, XOR, base62-encode, sign, and format a token.

        Wire format of the XOR'd blob (before base62):
            [salt (N bytes)] [payload (M bytes)] [padding (P bytes)]

        Salt is prepended, padding is appended. Both are stripped on decode.
        The XOR mask is derived from key + salt, so each token has a unique
        stream. Padding (when enabled) rounds the total to a fixed bucket
        size so token length doesn't leak payload size.

        A payload wider than this engine can encode is refused here, before any
        work is done on it and before the converter is reached: the converter's
        refusal is about digits in an alphabet, which says nothing to a caller
        who handed in a reference string or a data dict.
        """
        if len(payload) > self._max_payload_bytes:
            raise ValueError(
                f"Token payload too large: {len(payload)} bytes "
                f"(max {self._max_payload_bytes} for salt_bytes={self.salt_bytes}, "
                f"pad_to_bucket={self.pad_to_bucket})"
            )

        record = self._encode_record

        # Generate per-token random salt, from the generator this thread owns.
        # It used to come from `secrets.token_bytes`, which asks the operating
        # system per call: the kernel's entropy path is a shared resource, and
        # eight bytes a token held twelve per cent of the machine's control
        # across twenty-four threads while LOSING throughput as threads were
        # added. The bytes are still fresh cryptographic random, never reused
        # and never derivable from another token's.
        salt = _token_bytes(self.salt_bytes) if self.salt_bytes > 0 else b""

        # Masks, both derived from state the engine computed once:
        # - Static mask (from key only) — used to obfuscate the salt itself
        # - Per-token mask (from key + salt) — used for the payload
        # This lets decode recover the salt first (using static mask),
        # then derive the per-token mask to decode the rest.
        static_mask = record.static_mask
        token_mask = record.token_mask(salt)

        # Obfuscate salt with static mask, payload with per-token mask
        salt_obf = _xor_with_mask(salt, static_mask) if salt else b""

        # Build payload portion (with optional padding)
        payload_portion = _pad_to_bucket(payload) if self.pad_to_bucket else payload

        payload_obf = _xor_with_mask(payload_portion, token_mask)

        # Concatenate: obfuscated salt + obfuscated payload
        obfuscated = salt_obf + payload_obf

        # Base62-encode with 0x01 sentinel (preserves leading zeros)
        b62_payload = _bytes_to_base62(obfuscated)

        # Build the prefix (everything before the separator)
        prefix = f"{record.version_char}{type_char}{b62_payload}"

        # Compute truncated HMAC over the prefix
        sig = record.sign(prefix.encode("utf-8"), self.signature_bytes)
        b62_sig = _bytes_to_base62(sig)

        return f"{prefix}{_SEP}{b62_sig}"

    # ── Decode ─────────────────────────────────────────────────────────

    def decode_ref(self, token: str) -> str | None:
        """Verify and decode a reference token.

        Returns the original reference string, or None if the token is
        invalid (bad signature, wrong type, corrupted).

        Args:
            token: The signed token string.

        Returns:
            Original reference string, or None.
        """
        result = self._decode(token, _TYPE_REF)
        if result is None:
            return None
        try:
            return result.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def decode_data(
        self, token: str
    ) -> dict[str, str | int | float | bool | None] | None:
        """Verify and decode a data token.

        Returns the original data dict, or None if the token is invalid,
        corrupted, or expired (past TTL).

        Args:
            token: The signed token string.

        Returns:
            Original data dict, or None.
        """
        result = self._decode(token, _TYPE_DATA)
        if result is None:
            return None

        try:
            raw = zlib.decompress(result)
            data = json.loads(raw)
        except zlib.error, json.JSONDecodeError, UnicodeDecodeError:
            return None

        # Defense-in-depth: the payload is HMAC-gated so an attacker can't reach
        # here with a non-dict, but a JSON scalar/list (e.g. an old token that
        # encoded a bare value) would make data.get("_exp") raise. Reject it.
        if not isinstance(data, dict):
            return None

        # Check expiration. `_exp` is written only by encode_data as an int (the
        # caller is barred from supplying it), but decode is fail-closed by
        # discipline: a present-but-non-numeric `_exp` cannot be proven unexpired,
        # so reject rather than crash on the comparison (mirrors the API-key path).
        exp = data.get("_exp")
        if exp is not None:
            if not isinstance(exp, (int, float)) or isinstance(exp, bool):
                return None
            if _time_realtime_ns() // _NS_PER_SECOND > exp:
                return None
            # Remove internal field from returned data
            del data["_exp"]

        return data

    def _decode(self, token: str, expected_type: str) -> bytes | None:
        """Internal: verify HMAC, XOR-decode, return raw payload bytes."""
        # Reject over-long tokens BEFORE the O(N²) base62 decode of the
        # signature (which runs pre-HMAC). A legitimate token is a small salted
        # payload + an 8-byte signature (~a dozen base62 chars); a 64 KB junk
        # token would otherwise burn hundreds of ms of unauthenticated CPU.
        # The widest payload any engine will mint is `_MAX_OBFUSCATED_BYTES`,
        # which is `_BASE_MAX_DIGITS` characters; this clears that with room to
        # spare, so it never rejects a well-formed token.
        if len(token) > _MAX_TOKEN_CHARS:
            return None
        # Split into prefix and signature
        sep_idx = token.rfind(_SEP)
        if sep_idx < 3:
            # Minimum prefix: version(1) + type(1) + payload(1+)
            return None

        prefix = token[:sep_idx]
        b62_sig = token[sep_idx + 1 :]

        if not b62_sig or len(b62_sig) > _MAX_SIG_CHARS:
            # An 8-byte HMAC is ~12 base62 chars; anything past _MAX_SIG_CHARS
            # is malformed and must be rejected before _base62_to_bytes runs.
            return None

        # Read version and type from prefix
        version_char = prefix[0]
        type_char = prefix[1]

        if type_char != expected_type:
            return None

        # Look up version
        version_idx = _VERSION_CHARS.find(version_char)
        if version_idx < 0:
            return None

        # Decode the signature bytes
        try:
            sig = _base62_to_bytes(b62_sig)
        except ValueError, OverflowError:
            return None

        prefix_bytes = prefix.encode("utf-8")

        # The version char names exactly one key (O(1) lookup). A genuine token
        # always carries the version of the key that signed it.
        matched = self._record_by_version.get(version_idx)
        if matched is not None:
            # If THIS key's HMAC verifies, accept; otherwise the token is
            # forged/corrupt. Do NOT fall back to trying every other key —
            # that only burns HMAC work and can't succeed for a well-formed
            # version char.
            if matched.verify(prefix_bytes, sig, self.signature_bytes):
                return self._extract_payload(prefix, matched)
            return None

        # No configured key matches this version char (e.g. the version was
        # retired). Fall back to trying all keys as a rotation safety net.
        for record in self._records:
            if record.verify(prefix_bytes, sig, self.signature_bytes):
                return self._extract_payload(prefix, record)

        return None

    def _extract_payload(self, prefix: str, record: _KeyRecord) -> bytes | None:
        """Extract, XOR-decode, strip salt + padding from a verified prefix."""
        b62_payload = prefix[2:]  # Skip version + type chars

        try:
            # Base62 → bytes (0x01 sentinel preserves exact byte length)
            obfuscated = _base62_to_bytes(b62_payload)
        except ValueError, OverflowError:
            return None

        salt_len = self.salt_bytes
        if len(obfuscated) < salt_len:
            return None

        # Step 1: Recover salt using static mask (key-only, no salt)
        static_mask = record.static_mask
        if salt_len > 0:
            salt = _xor_with_mask(obfuscated[:salt_len], static_mask)
            token_mask = record.token_mask(salt)
        else:
            token_mask = static_mask

        # Step 2: Decode payload portion using per-token mask
        payload_obf = obfuscated[salt_len:]
        payload_portion = _xor_with_mask(payload_obf, token_mask)

        # Step 3: Strip padding if enabled
        if self.pad_to_bucket:
            return _unpad_from_bucket(payload_portion)

        return payload_portion

    # ── Utility ────────────────────────────────────────────────────────

    def is_valid_ref(self, token: str) -> bool:
        """Check if a token is a valid reference token (without decoding)."""
        return self.decode_ref(token) is not None

    def is_valid_data(self, token: str) -> bool:
        """Check if a token is a valid, non-expired data token."""
        return self.decode_data(token) is not None


# ── Model Mixins ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True, init=False)
class APIKeyResult:
    """Result of SignedAPIKeyMixin.generate().

    Attributes:
        instance: The saved model instance (key_hash, key_prefix set).
        raw_key: The full signed key string. Show once to the user,
            then discard — it cannot be recovered.
    """

    instance: object
    raw_key: str

    def __init__(self, instance: object, raw_key: str) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, and built once per generated API key.
        """
        object_setattr(self, "instance", instance)
        object_setattr(self, "raw_key", raw_key)


@dataclass(frozen=True, slots=True, init=False)
class KeyMaterial:
    """A freshly minted key, before any row holds it.

    Attributes:
        raw_key: The signed key a caller presents. Shown once.
        reference_hash: What ``key_hash`` stores for it: the SHA-256 of the
            random reference the signature wraps.
        key_prefix: The display fragment stored beside the hash.
    """

    raw_key: str
    reference_hash: str
    key_prefix: str

    def __init__(self, raw_key: str, reference_hash: str, key_prefix: str) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Frozen, and built once per minted or rotated key.
        """
        object_setattr(self, "raw_key", raw_key)
        object_setattr(self, "reference_hash", reference_hash)
        object_setattr(self, "key_prefix", key_prefix)


def _needs_token(current_value: str | None) -> bool:
    """Check if token needs generation."""
    return current_value is None or current_value == ""


#: Serialises the first build of a model's token engine: once per model per
#: process, never on a read once it is built.
_TOKEN_ENGINE_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True, eq=False)
class TokenEngineSpec:
    """A signed-token model's ``TokenConfig``, and the engine built from it.

    Literal keys are built into the engine at class creation (a bad key is
    refused there, as it always was). Keys the deployment derives
    (:class:`DerivedSigningKeys`) are derived when the model first signs or
    reads a token, so creating the class -- importing its module -- needs no
    secret. Either way the engine is built once per process and published
    whole through ``built``; every later read is one attribute load on a
    pinned slot, with no derivation on a request.
    """

    keys: DerivedSigningKeys | tuple[SigningKey, ...]
    signature_bytes: int
    salt_bytes: int
    pad_to_bucket: bool
    built: ProcessSlot[TokenEngine]

    @classmethod
    def derived(cls, family: SecretFamily, context: str) -> TokenEngineSpec:
        """An engine over ``family``'s keys for ``context``, derived at first
        use: what a registration made at import (a one-time link purpose)
        holds, so the import needs no secret. :func:`derived_token_engine` is
        the same engine built at once."""
        return _token_engine_spec(
            f"{family.setting}:{context}",
            {"keys": DerivedSigningKeys(family, context)},
        )

    def engine(self) -> TokenEngine:
        """The engine, built on first use."""
        engine = self.built.value
        if engine is not None:
            return engine
        with _TOKEN_ENGINE_LOCK:
            engine = self.built.value
            if engine is None:
                keys = (
                    self.keys.derive()
                    if isinstance(self.keys, DerivedSigningKeys)
                    else list(self.keys)
                )
                engine = TokenEngine(
                    keys=keys,
                    signature_bytes=self.signature_bytes,
                    salt_bytes=self.salt_bytes,
                    pad_to_bucket=self.pad_to_bucket,
                )
                self.built.value = engine
        return engine


def _token_engine_spec(
    owner: str, config_dict: Mapping[str, object]
) -> TokenEngineSpec:
    """``owner``'s ``TokenConfig`` read into a :class:`TokenEngineSpec`."""
    keys = config_dict.get("keys")
    if not keys:
        raise ValueError(
            f"{owner}.TokenConfig.keys is required — provide at least one "
            f"SigningKey, or the deployment's (api_key_signing_keys(table))"
        )
    if isinstance(keys, DerivedSigningKeys):
        held: DerivedSigningKeys | tuple[SigningKey, ...] = keys
    elif isinstance(keys, (list, tuple)) and all(
        isinstance(k, SigningKey) for k in keys
    ):
        held = tuple(keys)
    else:
        raise TypeError(
            f"{owner}.TokenConfig.keys is a list of SigningKey or the "
            f"deployment's (api_key_signing_keys(table)), not {type(keys).__name__}"
        )
    spec = immortal(
        TokenEngineSpec(
            keys=held,
            signature_bytes=int(config_dict.get("signature_bytes", 8)),
            salt_bytes=int(config_dict.get("salt_bytes", _DEFAULT_SALT_BYTES)),
            pad_to_bucket=bool(config_dict.get("pad_to_bucket", False)),
            built=immortal(ProcessSlot()),
        )
    )
    if not isinstance(held, DerivedSigningKeys):
        spec.engine()
    return spec


class SignedSessionMixin(_Model):
    """Model mixin for session models with signed tokens.

    Adds a ``token`` field (unique, indexed) that stores the raw session
    reference in the database. The signed version (for cookies) is produced
    by the class-level TokenEngine.

    Subclasses must define a ``TokenConfig`` inner class:

        class MySession(SignedSessionMixin, TimestampMixin, Model):
            class TokenConfig:
                keys = [SigningKey(secret="sess-key-2026", version=1)]

            user_id: int = Field()

    The mixin provides:
    - ``token`` field auto-generated on first save
    - ``signed_token`` property for cookie values
    - ``from_signed_token()`` classmethod for DB lookup
    """

    class Meta:
        abstract = True

    _token_spec: ClassVar[TokenEngineSpec]

    #: The ``save`` that follows this mixin on the composing model's MRO,
    #: resolved once by ``__init_subclass__``. See :func:`bind_mro_successor`.
    _signed_session_base_save: ClassVar[Callable[..., object]]

    # Raw token stored in DB — the reference that gets signed for cookies.
    # exclude=True because it IS the credential: the cookie is signed from this
    # value, so anyone holding it can be re-signed into a valid session by the
    # same engine. It must never leave the process through to_dict(), a generic
    # view or a ModelSerializer, all of which honour the marker.
    token: str | None = _ModelField(
        default=None,
        unique=True,
        index=True,
        exclude=True,
    )

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        # Resolved before the TokenConfig question below, because a class that
        # defers its engine still composes a save and still writes through it.
        bind_mro_successor(cls, SignedSessionMixin, "save", "_signed_session_base_save")

        config = cls.__dict__.get("TokenConfig")
        if config is None:
            # Abstract or intermediate class: the concrete one declares it.
            return
        cls._token_spec = _token_engine_spec(cls.__name__, config.__dict__)

    @classmethod
    def token_engine(cls) -> TokenEngine:
        """The model's token engine (built on first use when its keys are the
        deployment's: :class:`TokenEngineSpec`)."""
        return cls._token_spec.engine()

    async def save(self, db=None, *, update_fields=None, _using=None):
        """Save with automatic token generation on first insert.

        ``_using`` mirrors the base ``Model.save`` signature so a QuerySet that
        constructs-then-saves (``create``/``get_or_create``/``update_or_create``
        forward ``_using=self._using``) keeps its bound connection; dropping it
        here made ``get_or_create`` raise on any signed-session model. It is
        forwarded down the save chain.
        """
        if _needs_token(self.token):
            self.token = token_urlsafe(32)
        # The base save this model composed, resolved at class creation rather
        # than reached through a zero-argument ``super()`` — see
        # ``_signed_session_base_save``. It is the same implementation super()
        # found, including when another mixin's save sits between this one and
        # Model, and it costs one attribute read on the instance's own class
        # instead of a load of a closure cell every thread shares.
        return await type(self)._signed_session_base_save(
            self, db=db, update_fields=update_fields, _using=_using
        )

    @property
    def signed_token(self) -> str:
        """The HMAC-signed token string for use in cookies.

        The raw ``self.token`` is XOR-obfuscated and signed. Safe to
        expose to clients — cannot be forged or read without the key.
        """
        if _needs_token(self.token):
            raise ValueError("Cannot sign token before save()")
        return self.token_engine().encode_ref(self.token)

    @classmethod
    def decode_signed_token(cls, signed: str) -> str | None:
        """Decode a signed token to the raw reference.

        Returns the raw token string for DB lookup, or None if the
        signature is invalid.

        This does NOT hit the database — it only verifies the HMAC.
        Use the returned token to query the session table.
        """
        return cls.token_engine().decode_ref(signed)

    @classmethod
    async def from_signed_token(cls, signed: str):
        """Verify a signed token and look up the session in the database.

        Returns the session instance, or None if the signature is invalid
        or the session doesn't exist.
        """
        raw_token = cls.token_engine().decode_ref(signed)
        if raw_token is None:
            return None
        return await cls.objects.filter(token=raw_token).first()


class SignedAPIKeyMixin(_Model):
    """Model mixin for API key models with signed tokens.

    Generates signed API keys that can be verified without a database hit
    (HMAC check rejects forgeries instantly). Only valid keys proceed to
    hash lookup in the database.

    Subclasses must define a ``TokenConfig`` inner class:

        class APIKey(SignedAPIKeyMixin, TimestampMixin, Model):
            class TokenConfig:
                keys = [SigningKey(secret="key-2026-q2", version=1)]
                key_display_prefix = "sk_myapp_"

            user_id: int = Field()
            name: str = Field(default="")

    The mixin provides:
    - Fields: key_hash, key_prefix, is_active, expires_at, scopes
    - ``generate()`` classmethod → (instance, raw_key)
    - ``verify()`` classmethod → instance or None
    """

    class Meta:
        abstract = True

    _token_spec: ClassVar[TokenEngineSpec]
    _key_display_prefix: ClassVar[str]

    # Fields added to the model.
    # key_hash is what a presented key is verified against and never leaves the
    # process; key_prefix is the display fragment that deliberately does. The
    # UNIQUE constraint is the btree the verification lookup uses — a second
    # index on the same column would only be another write per key minted.
    key_hash: str = _ModelField(unique=True, exclude=True)
    key_prefix: str = _ModelField(default="")
    is_active: bool = _ModelField(default=True)
    # The instant the key stops authenticating, None for never. TIMESTAMPTZ:
    # SQL can list and purge expired keys by comparing instants, and a verify
    # compares a datetime rather than parsing text on every lookup. A naive
    # datetime names no instant and is refused on write.
    expires_at: datetime | None = _ModelField(default=None)
    scopes: str = _ModelField(default="*")

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)

        config = cls.__dict__.get("TokenConfig")
        if config is None:
            # Abstract or intermediate class: the concrete one declares it.
            return
        config_dict = config.__dict__
        cls._token_spec = _token_engine_spec(cls.__name__, config_dict)
        cls._key_display_prefix = config_dict.get("key_display_prefix", "sk_")

    @classmethod
    def token_engine(cls) -> TokenEngine:
        """The model's token engine (built on first use when its keys are the
        deployment's: :class:`TokenEngineSpec`)."""
        return cls._token_spec.engine()

    @classmethod
    async def generate(cls, db=None, **model_kwargs) -> APIKeyResult:
        """Generate a new signed API key.

        Creates a cryptographically random reference, signs it with the
        TokenEngine, hashes it for storage, and saves the model.

        The raw key is returned in ``APIKeyResult.raw_key`` — show it
        once to the user. It cannot be recovered after this call.

        Args:
            db: The connection to write on. A caller that authorized this
                minting inside a transaction passes that transaction's handle,
                so the authorization and the key are one atomic act and a
                failure after either leaves no key behind. The parameter was
                documented and not accepted, so every caller minted outside
                whatever transaction it had open.
            **model_kwargs: Additional fields for the model (e.g., user_id, name).

        Returns:
            APIKeyResult with the saved instance and the raw key string.
        """
        material = cls.new_key_material()
        instance = cls(
            key_hash=material.reference_hash,
            key_prefix=material.key_prefix,
            **model_kwargs,
        )
        await instance.save(db=db)

        return APIKeyResult(instance=instance, raw_key=material.raw_key)

    @classmethod
    def new_key_material(cls) -> KeyMaterial:
        """Mint a signed key without storing it.

        A cryptographically random reference, its SHA-256 for ``key_hash``
        (fast and appropriate for a high-entropy secret), and the reference
        signed by this model's token engine behind its display prefix. What
        :meth:`generate` stores in a new row, and what a rotation writes into
        an existing one.
        """
        reference = token_urlsafe(32)
        signed = cls.token_engine().encode_ref(reference)
        raw_key = f"{cls._key_display_prefix}{signed}"
        return KeyMaterial(
            raw_key=raw_key,
            reference_hash=sha256_hex(reference.encode("utf-8")),
            key_prefix=raw_key[:16],
        )

    @classmethod
    def reference_hash(cls, raw_key: str) -> str | None:
        """Phase one of verification: the stored hash a raw key refers to.

        Strips the display prefix and verifies the HMAC signature — no database
        hit, so a forgery costs nothing — then returns the SHA-256 of the
        recovered reference, which is exactly the value stored in ``key_hash``.
        Returns None when the key is not one this model ever issued.

        Split out so a caller that memoizes verified keys can key its cache on
        the reference hash without re-deriving it, and so a forged key can be
        refused before it reaches either the cache or the database.
        """
        prefix = cls._key_display_prefix
        if not raw_key.startswith(prefix):
            return None
        signed = raw_key[len(prefix) :]
        reference = cls.token_engine().decode_ref(signed)
        if reference is None:
            return None
        return sha256_hex(reference.encode("utf-8"))

    @classmethod
    async def verify_reference_hash(cls, reference_hash: str, db=None):
        """Phase two of verification: look up an already-authenticated hash.

        Takes the output of :meth:`reference_hash` — the signature is already
        proven — and applies the database-backed half: the active-row lookup and
        the expiry check. Returns the instance, or None when the key is unknown,
        revoked or expired.
        """
        qs = cls.objects
        if db is not None:
            qs = qs.using(db)
        instance = await qs.filter(key_hash=reference_hash, is_active=True).first()

        if instance is None:
            return None

        # A TIMESTAMPTZ column reads back as an aware instant: the comparison
        # is between instants, with nothing to parse and nothing that can be
        # malformed.
        if instance.expires_at is not None and _utc_now() > instance.expires_at:
            return None

        return instance

    @classmethod
    async def verify(cls, raw_key: str, db=None):
        """Verify an API key and return the model instance.

        Two-phase verification:
        1. Strip display prefix, verify HMAC signature (no DB hit —
           rejects forgeries instantly)
        2. Hash the reference, look up by key_hash in DB
        3. Check is_active and expires_at

        Returns:
            The API key model instance, or None if invalid/inactive/expired.
        """
        reference_hash = cls.reference_hash(raw_key)
        if reference_hash is None:
            return None
        return await cls.verify_reference_hash(reference_hash, db=db)

    @classmethod
    def verify_signature_only(cls, raw_key: str) -> bool:
        """Check if a key has a valid HMAC signature without DB lookup.

        Useful for fast rejection of forged keys at the middleware layer.
        """
        prefix = cls._key_display_prefix
        if not raw_key.startswith(prefix):
            return False
        signed = raw_key[len(prefix) :]
        return cls.token_engine().decode_ref(signed) is not None


# ── Exports ─────────────────────────────────────────���──────────────────────

__all__ = [
    "API_KEY_SECRETS",
    "SESSION_SECRETS",
    "SecretFamily",
    "SigningKey",
    "api_key_signing_keys",
    "deployment_secrets",
    "derive_secret",
    "derive_signing_keys",
    "derived_token_engine",
    "DerivedSigningKeys",
    "TokenEngineSpec",
    "session_auth_hash_secrets",
    "session_signing_keys",
    "TokenEngine",
    "SignedSessionMixin",
    "SignedAPIKeyMixin",
    "APIKeyResult",
    "KeyMaterial",
]


# The token engine's own classes. `TokenEngine` is one instance per application
# whose methods run on every signed cookie and every API key, `_KeyRecord` its
# per-key entry, and `APIKeyResult` is built per key verification. `SigningKey`
# is built at configuration rather than per request, and is pinned with them
# because it is in both of the others' MROs' reach and the pin costs one call.
for _signing_class in (
    SigningKey,
    _KeyRecord,
    TokenEngine,
    APIKeyResult,
    KeyMaterial,
    TokenEngineSpec,
    DerivedSigningKeys,
):
    pin_class(_signing_class)

del _signing_class
