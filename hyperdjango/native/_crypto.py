"""
Crypto operations — argon2id password hashing, HMAC signing.

Uses argon2-cffi for modern password hashing (PHC winner, memory-hard).
"""

import _hmac
import _md5
import _sha1
import _sha2
import hashlib
import hmac
from typing import Final

import argon2

from hyperdjango._hyperdjango_native import (
    _immortalize,
    random_bytes_native,
    random_unit_native,
    token_urlsafe_native,
)

# ── Unified HMAC-SHA256 helpers ────────────────────────────────────────────
#
# Single source of truth for all HMAC signing across the platform.
#
# Callers MUST use these helpers instead of `hmac.new(...).hexdigest()`.
# The latter pattern creates a Python HMAC object per call (~10% slower at
# typical public-ID input sizes) AND forces allocation of a 64-char hex
# string when most callers truncate to 16/32 chars.
#
# Input contract:
#   key:    bytes (call caller's .encode() once before the hot loop)
#   message: bytes (same)
# Output:
#   hmac_sha256_hex(key, msg) → 64-char hex str (full digest)
#   hmac_sha256_hex_truncated(key, msg, n) → first n hex chars (first n//2 bytes)
#   hmac_sha256_bytes(key, msg) → 32-byte digest
#   hmac_sha256_bytes_truncated(key, msg, n) → first n bytes
#
# The truncated variants avoid hex-encoding bytes you don't need.
#
# ── Which backend, and why it is chosen by SIZE ────────────────────────────
#
# CPython ships two HMAC implementations and these helpers use both.
#
# `_hashlib.hmac_digest` (reached here through `hmac.digest`) is OpenSSL's,
# and its hashing runs on the CPU's SHA instructions — 1.45 GB/s measured by
# `scripts/bench_hmac_paths.py` on Apple Silicon. Its fixed per-call cost,
# however, is a provider fetch inside OpenSSL, and that fetch is serialized
# process-wide. `benchmarks.scaling` measured what that means for a platform
# that signs on every request: the short-message call sits on a ceiling of
# about 1.1 M calls/sec no matter how many threads ask for it — 1.09 M/s on
# eight threads and 1.09 M/s on twenty-four, against a control that scales
# 8.4x and 11.5x. The same OpenSSL call over a 64 KiB message scales at 82-88%
# of that control, which is the proof that the hashing is parallel and the
# fixed per-call setup is not.
#
# `_hmac.compute_digest` is CPython's bundled HACL* implementation. It touches
# no global state at all, so it scales: 2.74 M/s on eight threads and 5.56 M/s
# on twenty-four (4.1x and 8.3x), 2.5x and 5.1x more signing than OpenSSL can
# deliver at the same widths. It hashes several times slower per byte, which
# does not matter while the message fits in a block or two and matters a great
# deal beyond that.
#
# So the dispatch is on length, not on preference. Every HMAC input the
# platform itself produces — a public id, a token prefix, a cursor, a session
# reference, a CSRF token — is a few dozen bytes, and takes the backend that
# scales; anything longer takes the one that hashes fast. The crossover sweep
# in `scripts/bench_hmac_paths.py` is what sets the constant: at and below it
# the two backends are within measurement noise on one thread, and above it
# OpenSSL pulls away (8x at 4 KiB). The key is measured too, because a key
# past the hash's block size is pre-hashed and stops being the short input the
# built-in was chosen for.

#: Longest key and message, in bytes, that take the built-in backend.
_BUILTIN_MAX_BYTES: Final[int] = 128

#: The two backends, bound once and pinned: a module-level name read on every
#: signature is exactly the shared reference count this dispatch exists to
#: avoid, and both objects live for the process.
_builtin_digest = _hmac.compute_digest
_openssl_digest = hmac.digest
_immortalize(_builtin_digest)
_immortalize(_openssl_digest)


# ── Where the key comes from matters as much as the backend ────────────────
#
# The helpers below scale with the machine only when neither argument is an
# ordinary object every thread shares. Each call takes and drops references on
# ``key`` and ``message`` — the argument load, ``len``, and the buffer the
# digest borrows — and on free-threaded 3.14t a reference taken by a thread that
# does not own the object is an atomic write to a count every such thread
# writes. ``scripts/bench_hmac_thread_scaling.py`` measured the same 21-byte
# signature at 24 threads: 102 % of the machine's control over bytes the calling
# thread made, 26 % over one ``bytes`` every thread shares, and 111 % over that
# same shared ``bytes`` pinned. The ordinary shared ``str`` a settings-keyed
# site calls ``.encode()`` on per request held 58 %; pinned, 111 %.
#
# A secret is fixed for the life of the object that signs with it, so it is
# encoded ONCE, where that object is built, by :func:`signing_key`, which pins
# the result. The per-request site then reads pinned bytes — no encode, no
# allocation, no shared count — whatever the application built its secret
# from (an ``os.environ`` read and an f-string are not pinned; a settings
# value is).


def signing_key(secret: str) -> bytes:
    """``secret`` as the key bytes the HMAC helpers take, encoded once and
    pinned for the life of the process.

    Call it where a signer is BUILT — an engine, a middleware, a resolved
    process secret — never per request: pinning is permanent, so it is only for
    a secret that lives as long as the process does.
    """
    return _immortalize(secret.encode("utf-8"))


def hmac_sha256_bytes(key: bytes, message: bytes) -> bytes:
    """Full 32-byte HMAC-SHA256 digest."""
    if len(message) <= _BUILTIN_MAX_BYTES and len(key) <= _BUILTIN_MAX_BYTES:
        return _builtin_digest(key, message, "sha256")
    return _openssl_digest(key, message, "sha256")


def hmac_sha256_bytes_truncated(key: bytes, message: bytes, n: int) -> bytes:
    """First n bytes of HMAC-SHA256 digest."""
    if len(message) <= _BUILTIN_MAX_BYTES and len(key) <= _BUILTIN_MAX_BYTES:
        return _builtin_digest(key, message, "sha256")[:n]
    return _openssl_digest(key, message, "sha256")[:n]


def hmac_sha256_hex(key: bytes, message: bytes) -> str:
    """Full 64-char hex HMAC-SHA256 digest."""
    if len(message) <= _BUILTIN_MAX_BYTES and len(key) <= _BUILTIN_MAX_BYTES:
        return _builtin_digest(key, message, "sha256").hex()
    return _openssl_digest(key, message, "sha256").hex()


def hmac_sha256_hex_truncated(key: bytes, message: bytes, n_hex_chars: int) -> str:
    """First n_hex_chars of the hex HMAC-SHA256 digest.

    Faster than `.hex()[:n]` because it only hex-encodes the bytes we need
    (hex-encoding 32 bytes when you want 16 chars wastes 24 bytes of work).
    """
    byte_count = (n_hex_chars + 1) // 2  # round up in case of odd n
    if len(message) <= _BUILTIN_MAX_BYTES and len(key) <= _BUILTIN_MAX_BYTES:
        return _builtin_digest(key, message, "sha256")[:byte_count].hex()[:n_hex_chars]
    return _openssl_digest(key, message, "sha256")[:byte_count].hex()[:n_hex_chars]


def hmac_sha256_verify(key: bytes, message: bytes, signature_hex: str) -> bool:
    """Constant-time comparison of a hex signature against the expected HMAC.

    Used by verify_signed_data and token verification paths. The comparison
    uses `hmac.compare_digest` to prevent timing side-channels.
    """
    if len(message) <= _BUILTIN_MAX_BYTES and len(key) <= _BUILTIN_MAX_BYTES:
        expected = _builtin_digest(key, message, "sha256").hex()
    else:
        expected = _openssl_digest(key, message, "sha256").hex()
    return hmac.compare_digest(signature_hex, expected)


def hmac_sha256_verify_truncated(
    key: bytes, message: bytes, signature_hex: str, n_hex_chars: int
) -> bool:
    """Constant-time compare of a TRUNCATED hex signature."""
    byte_count = (n_hex_chars + 1) // 2
    if len(message) <= _BUILTIN_MAX_BYTES and len(key) <= _BUILTIN_MAX_BYTES:
        digest = _builtin_digest(key, message, "sha256")
    else:
        digest = _openssl_digest(key, message, "sha256")
    expected = digest[:byte_count].hex()[:n_hex_chars]
    return hmac.compare_digest(signature_hex, expected)


# ── The hash authority: SHA-256, MD5, SHA-1 one-shots ─────────────────────
#
# Every plain digest the platform computes goes through these — an API key
# hashed for lookup on every key-authenticated request, a signed token's
# reference on every verify, a response's ETag, a cache key past its length
# bound, a feed's ETag, a template string's cache key — so ``hashlib`` is
# imported nowhere else in the package and the backend is decided in one
# place, by SIZE, for the reason the HMAC helpers above give.
#
# ``hashlib.sha256`` and ``hashlib.md5`` are OpenSSL's: a hash object per
# call, and inside it the same serialised provider fetch that caps the HMAC
# path — the scaling bench read a 32-byte ``hashlib.sha256`` object at eight
# per cent of the machine's control on twenty-four threads, and pinning its
# type changed nothing because the fetch is not a reference count. The
# builtin ``_sha2``/``_md5``/``_sha1`` modules are CPython's bundled
# implementations: no global state, so they scale — but each call allocates
# an instance of the module's own heap type, which takes a reference on that
# type, so the types are pinned here with the functions. With the type pinned
# the builtin SHA-256 object read seventy-two per cent of control where
# OpenSSL's read seven. The crossover is the HMAC one: at and below it the
# two are within noise on one thread and the builtin wins at width; above it
# OpenSSL's per-byte speed pulls away and the fetch is amortised.

#: The three builtin constructors and OpenSSL's two, bound once and pinned.
_builtin_sha256 = _sha2.sha256
_builtin_md5 = _md5.md5
_builtin_sha1 = _sha1.sha1
_openssl_sha256 = hashlib.sha256
_openssl_md5 = hashlib.md5
for _hash_constructor in (
    _builtin_sha256,
    _builtin_md5,
    _builtin_sha1,
    _openssl_sha256,
    _openssl_md5,
):
    _immortalize(_hash_constructor)

#: The heap types those constructors allocate an instance of per call.
_BUILTIN_HASH_TYPES: Final[tuple[type, ...]] = (
    _sha2.SHA256Type,
    _md5.MD5Type,
    _sha1.SHA1Type,
)
for _hash_type in _BUILTIN_HASH_TYPES:
    _immortalize(_hash_type)


def sha256_bytes(message: bytes) -> bytes:
    """Full 32-byte SHA-256 digest."""
    if len(message) <= _BUILTIN_MAX_BYTES:
        return _builtin_sha256(message).digest()
    return _openssl_sha256(message).digest()


def sha256_hex(message: bytes) -> str:
    """Full 64-char hex SHA-256 digest."""
    if len(message) <= _BUILTIN_MAX_BYTES:
        return _builtin_sha256(message).hexdigest()
    return _openssl_sha256(message).hexdigest()


def sha256_hex_truncated(message: bytes, n_hex_chars: int) -> str:
    """First ``n_hex_chars`` of the hex SHA-256 digest; hex-encodes only the
    bytes it needs."""
    byte_count = (n_hex_chars + 1) // 2
    if len(message) <= _BUILTIN_MAX_BYTES:
        digest = _builtin_sha256(message).digest()
    else:
        digest = _openssl_sha256(message).digest()
    return digest[:byte_count].hex()[:n_hex_chars]


def md5_hex(message: bytes) -> str:
    """Full 32-char hex MD5 — a fingerprint (ETags, cache keys, hashed file
    names), never a security primitive."""
    if len(message) <= _BUILTIN_MAX_BYTES:
        return _builtin_md5(message).hexdigest()
    return _openssl_md5(message, usedforsecurity=False).hexdigest()


def md5_hex_truncated(message: bytes, n_hex_chars: int) -> str:
    """First ``n_hex_chars`` of the hex MD5 fingerprint."""
    byte_count = (n_hex_chars + 1) // 2
    if len(message) <= _BUILTIN_MAX_BYTES:
        digest = _builtin_md5(message).digest()
    else:
        digest = _openssl_md5(message, usedforsecurity=False).digest()
    return digest[:byte_count].hex()[:n_hex_chars]


def md5_hasher() -> _md5.MD5Type:
    """An incremental MD5 fingerprint for the rare caller that folds many
    pieces in (an asset manifest at startup); the builtin, so it reaches no
    OpenSSL state."""
    return _builtin_md5()


def sha1_bytes(message: bytes) -> bytes:
    """Full 20-byte SHA-1 — only the WebSocket accept key needs one, and it is
    always short, so it is the builtin without a size branch."""
    return _builtin_sha1(message).digest()


# Singleton hasher — argon2id with secure defaults
# time_cost=3, memory_cost=65536 (64MB), parallelism=4
_hasher = argon2.PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=argon2.Type.ID,
)


def hash_password(password: str) -> str:
    """Hash a password using argon2id.

    Encodes to UTF-8 bytes before hashing to support all unicode passwords.
    Returns an argon2id hash string:
        $argon2id$v=19$m=65536,t=3,p=4$<salt>$<hash>
    """
    return _hasher.hash(password.encode("utf-8"))


def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against an argon2id hash."""
    try:
        return _hasher.verify(password_hash, password.encode("utf-8"))
    except argon2.exceptions.VerifyMismatchError:
        return False
    except argon2.exceptions.InvalidHashError:
        return False


def needs_rehash(password_hash: str) -> bool:
    """Check if hash parameters are outdated and should be re-hashed on next login."""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except argon2.exceptions.InvalidHashError:
        # Hash string can't be parsed (corrupt/legacy/foreign format) — it is
        # unusable as-is, so signal that it must be re-hashed on next login.
        return True


# ── The entropy authority ───────────────────────────────────────────────────
#
# Every random value a request path draws — a CSRF token, a session id, a
# query nonce, a WebSocket mask, a jittered backoff, the stampede threshold
# on a cache read — comes from ``hyperdjango.native.random_bytes``: a ChaCha
# generator the calling thread owns, seeded once per thread from the
# operating system, no syscall and nothing shared afterwards. ``secrets`` and
# ``os.urandom`` ask the kernel per call, and that entropy path is one shared
# resource: eight bytes a call held twelve per cent of the machine's control
# on twenty-four threads and LOST throughput as threads were added (the
# ``token_salt_os`` row); the ``random`` module's functions are methods on one
# process-wide ``Random`` instance whose state every call mutates under its
# lock. The shapes below are the ``secrets`` ones — same alphabets, same
# lengths — over the thread-owned bytes.
#
# The two shapes a request path draws most — the URL-safe token (a session id,
# a CSRF token, a signed-token reference) and the unit float (the stampede
# threshold on every cache hit, a backoff's jitter) — are built natively in the
# same call that draws the bytes, because composing them here reached shared
# objects per call: ``base64.urlsafe_b64encode`` is ``b64encode(s).translate(
# _urlsafe_encode_translation)``, a module-level table in the standard library
# every minting thread took a reference on, and the float went through
# ``int.from_bytes``, a classmethod looked up by name on the int type per draw.
# Both are the natives themselves, bound here and pinned, so a caller's
# ``from ... import token_urlsafe`` holds the pinned builtin and no Python frame
# stands between it and the draw.

_random_bytes = random_bytes_native
_immortalize(_random_bytes)

#: ``token_urlsafe(nbytes) -> str`` — ``nbytes`` of randomness as unpadded
#: URL-safe base64, the form ``secrets.token_urlsafe`` produces: 43 characters
#: for 32 bytes. Refuses a negative count or one past 4096 bytes (ValueError).
token_urlsafe = token_urlsafe_native
_immortalize(token_urlsafe)

#: ``random_unit() -> float`` — a float in ``[0.0, 1.0)`` with 53 random bits,
#: on the grid ``random.random`` draws on, from the thread's own generator.
random_unit = random_unit_native
_immortalize(random_unit)


def token_bytes(nbytes: int) -> bytes:
    """``nbytes`` of cryptographic randomness from the thread's own generator."""
    return _random_bytes(nbytes)


def token_hex(nbytes: int) -> str:
    """``nbytes`` of randomness as ``2 * nbytes`` lowercase hex characters."""
    return _random_bytes(nbytes).hex()


def random_uniform(low: float, high: float) -> float:
    """A float in ``[low, high)``, for a jittered delay."""
    return low + (high - low) * random_unit()


def generate_token(nbytes: int = 32) -> str:
    """Generate a cryptographically secure random token."""
    return token_urlsafe(nbytes)


def sign_data(data: str, secret: str) -> str:
    """Sign data with HMAC-SHA256. Uses the unified HMAC helper.

    Encodes ``secret`` on every call; a signer that lives past one call holds
    ``signing_key(secret)`` and uses :func:`sign_data_with_key`.
    """
    return sign_data_with_key(data, secret.encode())


def sign_data_with_key(data: str, key: bytes) -> str:
    """:func:`sign_data` over key bytes already derived (``signing_key``)."""
    sig = hmac_sha256_hex(key, data.encode())
    return f"{data}.{sig}"


def verify_signed_data(signed: str, secret: str) -> str | None:
    """Verify and extract data from a signed string. Returns None if invalid."""
    return verify_signed_data_with_key(signed, secret.encode())


def verify_signed_data_with_key(signed: str, key: bytes) -> str | None:
    """:func:`verify_signed_data` over key bytes already derived; constant-time."""
    if "." not in signed:
        return None
    data, sig = signed.rsplit(".", 1)
    if hmac_sha256_verify(key, data.encode(), sig):
        return data
    return None
