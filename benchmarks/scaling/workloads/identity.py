"""Signing and opaque identifiers — the crypto every authenticated request runs.

Three subjects, all on the request path of any application with sessions or
opaque ids, and the rows that took each of them apart when the number came
back wrong:

``hmac_sha256_hex``   the unified HMAC helper every signing site in the platform
                      routes through. When it was one call into OpenSSL — no
                      lock, no cache, no shared mutable state in Python — it
                      reached a fifth of the control at width. The HMAC ladder
                      below found the reason, OpenSSL's per-call provider fetch,
                      and the helper takes CPython's built-in HACL* backend for
                      short inputs now and reads above the control.
``token_encode_ref``  ``TokenEngine.encode_ref`` — what minting a signed session
                      cookie or API key token costs. One engine for the process,
                      as an application has, so this measures reaching a shared
                      engine as much as the crypto.
``public_id_encode``  ``IDManager.encode`` in SIGNED mode, which a list page
                      runs once per row. Its memoization cache was one
                      process-wide ``OrderedDict`` behind a ``threading.Lock``
                      taken on the HIT as well as on the miss, and this row is
                      what measured that going backwards with width. The cache
                      belongs to the calling thread now, and the hit-path rows
                      below are what found what was left after that.

The diagnostic rows are kept rather than deleted once they have answered their
question. They are the measurement a later change is read against, and three
of them — the OpenSSL call at width, the memoized pure function, and the
base62 encoder above 128 bits — are standing ceilings that anything built on
them inherits. The ones that measure a shape the platform no longer runs are
registered with a ``reference`` reason, so the ledger keeps re-reading them
without listing them as work.
"""

import _hashlib
import _hmac
import hashlib
import hmac
import secrets
from collections import OrderedDict
from collections.abc import Callable
from functools import lru_cache
from typing import Final

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import (
    drive_ready_coroutine,
    own_bytes,
    own_str,
)
from benchmarks.scaling.workloads._orgs_fixtures import (
    ORG_PERMISSION,
    org_request,
    session_payload,
    session_user,
    warm_api_key,
)
from hyperdjango.auth.user import SessionUser, User
from hyperdjango.auth.user_api_keys import (
    UserAPIKeyAuth,
    UserAPIKeyMixin,
    _OwnerAuthority,
    _UserVerifiedKey,
)
from hyperdjango.guard.decorator import guard
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardSpec
from hyperdjango.immortal import immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.native import _crypto, _tls_get, _tls_set
from hyperdjango.native import random_bytes as _random_bytes
from hyperdjango.native import xor_bytes as _native_xor_bytes
from hyperdjango.native._crypto import hmac_sha256_hex, sha256_hex
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.orgs.context import current_principal
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.public_id import (
    IDConfig,
    IDManager,
    IDMode,
    IDStrategy,
    PublicIDMixin,
)
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.signing import (
    _BASE62,
    SignedSessionMixin,
    SigningKey,
    TokenEngine,
    _base62_to_bytes,
    _bytes_to_base62,
)
from hyperdjango.tenancy import ORG_TENANT_TYPE, set_tenant
from hyperdjango.threadstate import thread_slot

_CRYPTO_COVERS = ("hyperdjango/native/_crypto.py",)
_SIGNING_COVERS = ("hyperdjango/signing.py",)
_PUBLIC_ID_COVERS = ("hyperdjango/public_id.py",)

ALPHABET = "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"
SECRET = "scaling-bench-secret-key-not-a-real-one-0123456789"

# One engine and one manager for the process, which is what an application
# builds at import time and every request then reaches through.
_ENGINE = TokenEngine(keys=[SigningKey(secret=SECRET, version=1)])
_IDS = IDManager(
    config=IDConfig(
        mode=IDMode.SIGNED,
        alphabet=ALPHABET,
        hmac_keys=[SECRET],
        table_name="books",
    )
)


def make_hmac_hex(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(key, message)

    return work


def make_token_encode_ref(_index: int) -> Callable[[int], None]:
    encode = _ENGINE.encode_ref
    reference = own_str("8f14e45fceea167a5a36dedd4bea2543")

    def work(_i: int) -> None:
        encode(reference)

    return work


def make_public_id_encode(_index: int) -> Callable[[int], None]:
    """Each thread encodes ITS OWN pk, which is what a list page does.

    Handing every thread the same pk would make this a pure contended-read
    measurement of one cache entry; handing each a different one keeps the
    measurement on the lookup path a page actually runs, and kept the old
    shared cache's lock on both its hit and its eviction path.
    """
    encode = _IDS.encode
    pk = 1000 + _index

    def work(_i: int) -> None:
        encode(pk)

    return work


def make_public_id_encode_own_manager(_index: int) -> Callable[[int], None]:
    """The same encode with the MANAGER per thread as well as the cache.

    The pair with ``public_id_encode`` is what separates the two remaining
    shared touches on this path from each other. Both rows run the identical
    cache hit; this one reaches it through an object no other thread holds, so
    the difference between the two is what calling a method on one shared
    manager — its own reference count, its config's, and its mode's — costs at
    width. An application builds one manager per model and shares it, so this
    row is a diagnosis and not a shape to copy.
    """
    manager = IDManager(
        config=IDConfig(
            mode=IDMode.SIGNED,
            alphabet=ALPHABET,
            hmac_keys=[SECRET],
            table_name="books",
        )
    )
    encode = manager.encode
    pk = 1000 + _index

    def work(_i: int) -> None:
        encode(pk)

    return work


@register
def _hmac_hex() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_sha256_hex",
        area="identity",
        make_work=make_hmac_hex,
        description="the unified HMAC-SHA256 helper over a 21-byte message",
        covers=_CRYPTO_COVERS,
    )


@register
def _token_encode_ref() -> ScalingWorkload:
    return ScalingWorkload(
        name="token_encode_ref",
        area="identity",
        make_work=make_token_encode_ref,
        description="TokenEngine.encode_ref minting a signed session token",
        covers=_SIGNING_COVERS,
    )


@register
def _public_id_encode() -> ScalingWorkload:
    return ScalingWorkload(
        name="public_id_encode",
        area="identity",
        make_work=make_public_id_encode,
        description="IDManager.encode in SIGNED mode through its per-thread cache",
        covers=_PUBLIC_ID_COVERS,
    )


@register
def _public_id_encode_own_manager() -> ScalingWorkload:
    return ScalingWorkload(
        name="public_id_encode_own_manager",
        area="identity",
        make_work=make_public_id_encode_own_manager,
        description="the same encode with the manager per thread, not shared",
        covers=_PUBLIC_ID_COVERS,
    )


# ── The HMAC bisection ─────────────────────────────────────────────────────
#
# ``hmac_sha256_hex`` was one call into OpenSSL that allocated one bytes object
# and one string. It had no lock, no cache and no shared mutable state, and it
# still reached only about a fifth of the control at width. The rows below took
# the call apart one step at a time so the cost could be named rather than
# guessed at, and because every pure helper the platform calls per request is
# built the same way, what they found is a rule and not a local fix: the cap is
# OpenSSL's per-call provider fetch, inside the library, and it does not move
# when the inputs are owned or pinned. The helper now hashes a short input with
# CPython's built-in HACL* backend and reads 118 % of the control; the OpenSSL
# rows stay as reference rows, the floor the size dispatch routes around.
#
# Read them as a ladder against ``hmac_sha256_hex`` itself, which is the
# shipped helper reached through a per-thread local over per-thread inputs:
#
#   shared_inputs     the same call with the key and message shared by every
#                     thread — what passing one module-level bytes costs; the
#                     only row of the ladder still near a fifth of the control
#                     against the shipped helper, and the reason every signer
#                     pins its key bytes where it is built
#   module_global     the helper reached as a module attribute per call
#   digest_inline_*   stdlib ``hmac.digest`` called directly, with and without
#                     the ``.hex()`` step
#   openssl_direct_*  ``_hashlib.hmac_digest`` called directly, which is what
#                     ``hmac.digest`` forwards to after two module-global loads
#                     and an ``isinstance`` tuple build
#   digestmod_call    the same with the digest named by the OpenSSL constructor
#                     object instead of the string "sha256"
#   sha256_digest     a plain hash, no HMAC — the floor OpenSSL itself imposes
#   bytes_hex         ``bytes.hex()`` alone, on bytes this thread made

_HASHLIB_COVERS = ("hyperdjango/native/_crypto.py",)

#: Inputs deliberately SHARED by every thread, for the row that measures what
#: that costs. Every other row builds its own.
SHARED_KEY = SECRET.encode("utf-8")
SHARED_MESSAGE = b"books:4271:2026-09-16"


def make_hmac_hex_shared_inputs(_index: int) -> Callable[[int], None]:
    key = SHARED_KEY
    message = SHARED_MESSAGE
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(key, message)

    return work


def make_hmac_hex_module_global(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")

    def work(_i: int) -> None:
        _crypto.hmac_sha256_hex(key, message)

    return work


def make_hmac_digest_inline_hex(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = hmac.digest

    def work(_i: int) -> None:
        digest(key, message, "sha256").hex()

    return work


def make_hmac_digest_inline_raw(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = hmac.digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def make_hmac_openssl_direct_raw(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = _hashlib.hmac_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def make_hmac_openssl_direct_hex(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = _hashlib.hmac_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256").hex()

    return work


def make_hmac_digestmod_call(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = hmac.digest
    digestmod = _hashlib.openssl_sha256

    def work(_i: int) -> None:
        digest(key, message, digestmod)

    return work


def make_sha256_digest(_index: int) -> Callable[[int], None]:
    message = own_bytes(b"books:4271:2026-09-16")
    sha256 = hashlib.sha256

    def work(_i: int) -> None:
        sha256(message).digest()

    return work


def make_bytes_hex(_index: int) -> Callable[[int], None]:
    blob = own_bytes(b"0123456789abcdef0123456789abcdef")

    def work(_i: int) -> None:
        blob.hex()

    return work


@register
def _hmac_hex_shared_inputs() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_hex_shared_inputs",
        area="identity",
        make_work=make_hmac_hex_shared_inputs,
        description="the helper over a key and message every thread shares",
        covers=_CRYPTO_COVERS,
        reference=(
            "A fixture that shares one unpinned key and one unpinned message "
            "across threads. Production shares a key only as pinned bytes "
            "(native._crypto.signing_key, TokenEngine's key record) and never "
            "shares a message, so this row keeps the price of an unpinned "
            "shared argument visible: about a quarter of the control, against "
            "the helper's 118 % over owned inputs."
        ),
    )


@register
def _hmac_hex_module_global() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_hex_module_global",
        area="identity",
        make_work=make_hmac_hex_module_global,
        description="the helper reached as a module attribute on every call",
        covers=_CRYPTO_COVERS,
    )


@register
def _hmac_digest_inline_hex() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_digest_inline_hex",
        area="identity",
        make_work=make_hmac_digest_inline_hex,
        description="stdlib hmac.digest plus .hex(), the helper's body inline",
        covers=_HASHLIB_COVERS,
        reference=(
            "The stdlib OpenSSL HMAC the platform helper stopped calling for "
            "short inputs: OpenSSL's per-call provider fetch caps it near a "
            "fifth of the control whatever the inputs, which is why "
            "native._crypto dispatches on size."
        ),
    )


@register
def _hmac_digest_inline_raw() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_digest_inline_raw",
        area="identity",
        make_work=make_hmac_digest_inline_raw,
        description="stdlib hmac.digest with no hex encoding",
        covers=_HASHLIB_COVERS,
        reference=(
            "The same OpenSSL HMAC without the hex step, which shows the .hex() "
            "call is not what caps it."
        ),
    )


@register
def _hmac_openssl_direct_raw() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_openssl_direct_raw",
        area="identity",
        make_work=make_hmac_openssl_direct_raw,
        description="_hashlib.hmac_digest called directly, no hex encoding",
        covers=_HASHLIB_COVERS,
        reference=(
            "OpenSSL's _hashlib.hmac_digest itself, the ceiling hmac.digest "
            "forwards to; the cap is inside the library, measured unchanged "
            "with the inputs pinned, and its 64 KiB twin scales above the "
            "control."
        ),
    )


@register
def _hmac_openssl_direct_hex() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_openssl_direct_hex",
        area="identity",
        make_work=make_hmac_openssl_direct_hex,
        description="_hashlib.hmac_digest called directly, plus .hex()",
        covers=_HASHLIB_COVERS,
        reference=(
            "The same OpenSSL call plus .hex(), the ladder step that ruled the "
            "hex encoding out."
        ),
    )


@register
def _hmac_digestmod_call() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_digestmod_call",
        area="identity",
        make_work=make_hmac_digestmod_call,
        description="hmac.digest with the OpenSSL constructor as the digestmod",
        covers=_HASHLIB_COVERS,
        reference=(
            "OpenSSL HMAC named by its constructor object instead of a string, "
            "the ladder step that ruled the digestmod spelling out."
        ),
    )


@register
def _sha256_digest() -> ScalingWorkload:
    return ScalingWorkload(
        name="sha256_digest",
        area="identity",
        make_work=make_sha256_digest,
        description="a plain hashlib.sha256 digest — no HMAC, the OpenSSL floor",
        covers=_HASHLIB_COVERS,
        reference=(
            "OpenSSL hashlib.sha256, the floor the hash authority routes "
            "around: native._crypto hashes 128 bytes or fewer with the builtin "
            "_sha2, which is what api_key_hash and response_etag read."
        ),
    )


@register
def _bytes_hex() -> ScalingWorkload:
    return ScalingWorkload(
        name="bytes_hex",
        area="identity",
        make_work=make_bytes_hex,
        description="bytes.hex() alone on a 32-byte value this thread made",
        covers=_HASHLIB_COVERS,
    )


# ── The public-id hit-path bisection ───────────────────────────────────────
#
# ``public_id_encode``'s cache is already the calling thread's own, reached
# through a native thread slot, and the row still sits near the bottom of the
# ledger — so what remains is on the way IN to that cache rather than in it.
# These two rows bracket it: the floor is the slot read and the two dictionary
# lookups with nothing shared anywhere, and the dispatch row adds exactly what
# ``encode`` does before it reaches the cache — a mode read off the shared
# config, compared against three members loaded from the module's enum.

_PROBE_SLOT: Final[int] = thread_slot("identity_bench.hit_path_probe")


def make_public_id_hit_floor(index: int) -> Callable[[int], None]:
    pk = 1000 + index
    cache: OrderedDict[int, str] = OrderedDict()
    cache[pk] = "floor"
    tables: OrderedDict[int, OrderedDict[int, str]] = OrderedDict()
    tables[0] = cache
    _tls_set(_PROBE_SLOT, tables)
    slot = _PROBE_SLOT
    get = _tls_get

    def work(_i: int) -> None:
        get(slot)[0].get(pk)

    return work


def make_public_id_hit_mode_dispatch(index: int) -> Callable[[int], None]:
    pk = 1000 + index
    cache: OrderedDict[int, str] = OrderedDict()
    cache[pk] = "floor"
    tables: OrderedDict[int, OrderedDict[int, str]] = OrderedDict()
    tables[0] = cache
    _tls_set(_PROBE_SLOT, tables)
    slot = _PROBE_SLOT
    get = _tls_get
    config = _IDS.config

    def work(_i: int) -> None:
        mode = config.mode
        if mode == IDMode.RAW:
            return
        if mode == IDMode.ENCODED:
            return
        if mode == IDMode.SIGNED:
            get(slot)[0].get(pk)

    return work


@register
def _public_id_hit_floor() -> ScalingWorkload:
    return ScalingWorkload(
        name="public_id_hit_floor",
        area="identity",
        make_work=make_public_id_hit_floor,
        description="a cache hit with nothing shared: one slot read, two dict gets",
        covers=_PUBLIC_ID_COVERS,
    )


@register
def _public_id_hit_mode_dispatch() -> ScalingWorkload:
    return ScalingWorkload(
        name="public_id_hit_mode_dispatch",
        area="identity",
        make_work=make_public_id_hit_mode_dispatch,
        description="the same hit behind encode's three shared enum comparisons",
        covers=_PUBLIC_ID_COVERS,
    )


# ── Naming the HMAC ceiling ────────────────────────────────────────────────
#
# The first pass of the bisection ruled out everything on the Python side: the
# helper, the way it is reached, the digestmod spelling, the ``.hex()`` step
# and the input objects all moved the single-thread number and left the
# eight- and twenty-four-thread numbers sitting on the same ceiling. These
# rows ask where the ceiling is instead of who walks into it.
#
#   large message     the same OpenSSL call over 64 KiB. If a call that does
#                     three thousand times the hashing scales, then what does
#                     not scale is the fixed per-call setup, not the hashing.
#   builtin_*         CPython's own HACL* HMAC (``_hmac.compute_digest``),
#                     which never enters OpenSSL and has no provider fetch
#   lru_cache_hit     a memoized pure function hit, which is what the token
#                     engine's static XOR mask is — on a free-threaded build
#                     functools.lru_cache takes a critical section per call

LARGE_MESSAGE_BYTES = 64 * 1024


def make_hmac_openssl_large(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(bytes(LARGE_MESSAGE_BYTES))
    digest = _hashlib.hmac_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def make_hmac_builtin_small(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(b"books:4271:2026-09-16")
    digest = _hmac.compute_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def make_hmac_builtin_large(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(bytes(LARGE_MESSAGE_BYTES))
    digest = _hmac.compute_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


@lru_cache(maxsize=256)
def _memoized_mask(key: SigningKey) -> bytes:
    return key.secret.encode("utf-8")[:8]


def make_lru_cache_hit(_index: int) -> Callable[[int], None]:
    key = SigningKey(secret=SECRET, version=1)
    memoized = _memoized_mask
    memoized(key)

    def work(_i: int) -> None:
        memoized(key)

    return work


def make_public_id_hit_config_read(index: int) -> Callable[[int], None]:
    pk = 1000 + index
    cache: OrderedDict[int, str] = OrderedDict()
    cache[pk] = "floor"
    tables: OrderedDict[int, OrderedDict[int, str]] = OrderedDict()
    tables[0] = cache
    _tls_set(_PROBE_SLOT, tables)
    slot = _PROBE_SLOT
    get = _tls_get
    config = _IDS.config

    def work(_i: int) -> None:
        config.mode
        get(slot)[0].get(pk)

    return work


@register
def _hmac_openssl_large() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_openssl_large",
        area="identity",
        make_work=make_hmac_openssl_large,
        description="the OpenSSL HMAC over a 64 KiB message this thread owns",
        covers=_HASHLIB_COVERS,
    )


@register
def _hmac_builtin_small() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_builtin_small",
        area="identity",
        make_work=make_hmac_builtin_small,
        description="CPython's built-in HMAC over the same 21-byte message",
        covers=_HASHLIB_COVERS,
    )


@register
def _hmac_builtin_large() -> ScalingWorkload:
    return ScalingWorkload(
        name="hmac_builtin_large",
        area="identity",
        make_work=make_hmac_builtin_large,
        description="CPython's built-in HMAC over a 64 KiB message",
        covers=_HASHLIB_COVERS,
    )


@register
def _lru_cache_hit() -> ScalingWorkload:
    return ScalingWorkload(
        name="lru_cache_hit",
        area="identity",
        make_work=make_lru_cache_hit,
        description="a functools.lru_cache hit on a shared frozen-dataclass key",
        covers=_SIGNING_COVERS,
        reference=(
            "A functools.lru_cache hit, the memo the token engine's static mask "
            "moved off because it is a critical section per call; no "
            "per-request path uses one (the one left, templating's engine build "
            "id, runs at engine construction)."
        ),
    )


@register
def _public_id_hit_config_read() -> ScalingWorkload:
    return ScalingWorkload(
        name="public_id_hit_config_read",
        area="identity",
        make_work=make_public_id_hit_config_read,
        description="the hit behind one shared-config attribute read, no enums",
        covers=_PUBLIC_ID_COVERS,
    )


# ── What is left in a token ────────────────────────────────────────────────
#
# With the engine's derived state pinned, ``token_encode_ref`` moved but did
# not reach the control. These two rows say what the remainder is made of: the
# salt, which is a fresh call into the operating system's entropy source on
# every token, and the same encode with the salt turned off, which also skips
# the per-token mask and the HMAC that derives it.

_UNSALTED_ENGINE = TokenEngine(
    keys=[SigningKey(secret=SECRET, version=1)], salt_bytes=0
)


def make_token_salt(_index: int) -> Callable[[int], None]:
    """The eight random bytes a salted token draws, from the shipped source.

    This used to be ``secrets.token_bytes``, which is ``os.urandom``, and that
    is what this row measured at twelve per cent of the machine's control while
    LOSING throughput with width — the kernel's entropy path is a shared
    resource and every token asked it. The salt comes from a generator the
    calling thread owns now. ``token_salt_os`` below is the same eight bytes
    asked of the operating system, kept as the ceiling this row is read
    against.
    """
    token_bytes = _random_bytes

    def work(_i: int) -> None:
        token_bytes(8)

    return work


def make_token_salt_os(_index: int) -> Callable[[int], None]:
    """The same eight bytes asked of the operating system per call.

    The diagnostic half of the pair. It is on no path any more; it is the
    measurement that says what moving off it was worth, and what a future
    caller reaching for ``secrets`` on a request path would pay.
    """
    token_bytes = secrets.token_bytes

    def work(_i: int) -> None:
        token_bytes(8)

    return work


def make_token_encode_ref_unsalted(_index: int) -> Callable[[int], None]:
    encode = _UNSALTED_ENGINE.encode_ref
    reference = own_str("8f14e45fceea167a5a36dedd4bea2543")

    def work(_i: int) -> None:
        encode(reference)

    return work


@register
def _token_salt() -> ScalingWorkload:
    return ScalingWorkload(
        name="token_salt",
        area="identity",
        make_work=make_token_salt,
        description="the eight random bytes every salted token draws",
        covers=_SIGNING_COVERS,
    )


@register
def _token_salt_os() -> ScalingWorkload:
    return ScalingWorkload(
        name="token_salt_os",
        area="identity",
        make_work=make_token_salt_os,
        description="the same eight bytes asked of the OS per call, the old source",
        covers=_SIGNING_COVERS,
        reference=(
            "The old salt source, secrets.token_bytes over the kernel's entropy "
            "path; every token draws from the thread's own generator now, which "
            "token_salt measures."
        ),
    )


@register
def _token_encode_ref_unsalted() -> ScalingWorkload:
    return ScalingWorkload(
        name="token_encode_ref_unsalted",
        area="identity",
        make_work=make_token_encode_ref_unsalted,
        description="the same token with the salt, its mask and its HMAC removed",
        covers=_SIGNING_COVERS,
    )


# The two pieces of work left inside a token once the salt is accounted for:
# turning the obfuscated bytes into base62 (twice per token, over a big
# integer) and the native XOR that obfuscates them.


def make_base62_encode_bytes(_index: int) -> Callable[[int], None]:
    blob = own_bytes(bytes(range(33)))
    encode = _bytes_to_base62

    def work(_i: int) -> None:
        encode(blob)

    return work


def make_base62_decode_bytes(_index: int) -> Callable[[int], None]:
    """The other direction, which is the one a REQUEST runs.

    A token is minted once, at login or when a key is issued; it is verified on
    every request that carries it, and verification decodes twice — the
    signature before the HMAC and the payload after it. So this row is closer
    to the served path than its encode twin, and it was the same defect: a
    Python integer built out of the digits only to be asked for its bit length
    and its bytes again.
    """
    code = own_str(_bytes_to_base62(bytes(range(33))))
    decode = _base62_to_bytes

    def work(_i: int) -> None:
        decode(code)

    return work


def make_token_decode_ref(_index: int) -> Callable[[int], None]:
    """Verifying a signed session cookie, which is what a request does.

    ``token_encode_ref`` is the mint; this is the check. Every request carrying
    a session cookie or an API key runs it: two base62 decodes, one truncated
    HMAC, two native XORs, all through one engine the whole process shares.
    """
    decode = _ENGINE.decode_ref
    token = own_str(_ENGINE.encode_ref("8f14e45fceea167a5a36dedd4bea2543"))

    def work(_i: int) -> None:
        decode(token)

    return work


def make_xor_bytes_native(_index: int) -> Callable[[int], None]:
    blob = own_bytes(bytes(range(33)))
    mask = own_bytes(bytes(range(32)))
    xor = _native_xor_bytes

    def work(_i: int) -> None:
        xor(blob, mask)

    return work


@register
def _base62_encode_bytes() -> ScalingWorkload:
    return ScalingWorkload(
        name="base62_encode_bytes",
        area="identity",
        make_work=make_base62_encode_bytes,
        description="a token's payload turned into base62, which happens twice",
        covers=_SIGNING_COVERS,
    )


@register
def _base62_decode_bytes() -> ScalingWorkload:
    return ScalingWorkload(
        name="base62_decode_bytes",
        area="identity",
        make_work=make_base62_decode_bytes,
        description="the same conversion back, which a verified token pays twice",
        covers=_SIGNING_COVERS,
    )


@register
def _token_decode_ref() -> ScalingWorkload:
    return ScalingWorkload(
        name="token_decode_ref",
        area="identity",
        make_work=make_token_decode_ref,
        description="TokenEngine.decode_ref verifying a signed session token",
        covers=_SIGNING_COVERS,
    )


@register
def _xor_bytes_native() -> ScalingWorkload:
    return ScalingWorkload(
        name="xor_bytes_native",
        area="identity",
        make_work=make_xor_bytes_native,
        description="the native cyclic XOR a token's payload is obfuscated with",
        covers=("hyperdjango/native/__init__.py",),
    )


def make_base62_encode_int64(_index: int) -> Callable[[int], None]:
    """The same encoder on a value that fits a machine register.

    ``base_encode`` used to convert a value under 2**128 entirely in Zig and
    hand everything above it back to Python — a ``PyNumber_Divmod`` per output
    digit, one tuple and one bignum each. Paired with ``base62_encode_bytes``,
    which feeds it a 272-bit integer, this row is what said the ceiling that
    path ran into was the Python objects and not the conversion: the register
    path held 97% of the control while the wide one held 49%. The wide path
    runs in native limbs now, and the pair still reads the same way — it is
    what a later change to either half is measured against.
    """
    value = (1 << 60) + _index
    encode = _BASE62.encode

    def work(_i: int) -> None:
        encode(value)

    return work


def make_token_payload_to_int(_index: int) -> Callable[[int], None]:
    """The line that used to stand in front of every base62 encode.

    ``_bytes_to_base62`` prepended a sentinel byte and read the result as one
    big-endian integer before it encoded anything: a bytes concatenation and a
    call reached through the ``int`` builtin and its type dictionary, on every
    token, twice. Paired with ``base62_encode_wide_int`` it accounted for
    ``base62_encode_bytes`` entirely, and it is what said which half carried the
    cost — this one went BACKWARDS with width while the conversion itself
    scaled.

    The converter takes bytes now and no integer is built, so nothing on a
    request runs this. It is kept because it is the cleanest standing
    measurement of the mechanism the C15 rule is about — a classmethod reached
    by name on a type — and the next path that reaches for one is read against
    it.
    """
    blob = own_bytes(bytes(range(33)))

    def work(_i: int) -> None:
        int.from_bytes(b"\x01" + blob, "big")

    return work


def make_base62_encode_wide_int(_index: int) -> Callable[[int], None]:
    """The wide encoder with the Python preamble taken off.

    ``base62_encode_bytes`` measures two things at once: building a 272-bit
    integer out of a token's payload bytes, and converting that integer to
    base62. This row is the second half alone, on an integer of exactly the
    width a token produces. Against ``base62_encode_bytes`` it says which of
    the two carries whatever does not scale, and against
    ``base62_encode_int64`` it says what the width itself costs.
    """
    value = int.from_bytes(bytes([1, *range(33)]), "big") + _index
    encode = _BASE62.encode

    def work(_i: int) -> None:
        encode(value)

    return work


@register
def _base62_encode_int64() -> ScalingWorkload:
    return ScalingWorkload(
        name="base62_encode_int64",
        area="identity",
        make_work=make_base62_encode_int64,
        description="the same base62 encoder on a value the native path handles",
        covers=_SIGNING_COVERS,
    )


@register
def _base62_encode_wide_int() -> ScalingWorkload:
    return ScalingWorkload(
        name="base62_encode_wide_int",
        area="identity",
        make_work=make_base62_encode_wide_int,
        description="the wide base62 encode alone, without building the integer",
        covers=_SIGNING_COVERS,
    )


@register
def _token_payload_to_int() -> ScalingWorkload:
    return ScalingWorkload(
        name="token_payload_to_int",
        area="identity",
        make_work=make_token_payload_to_int,
        description="the sentinel concat and int.from_bytes a token used to pay twice",
        covers=_SIGNING_COVERS,
        reference=(
            "The sentinel concat and int.from_bytes no token runs any more (the "
            "base62 converter takes bytes); kept as the standing measurement of "
            "a classmethod reached by name on a builtin type, which "
            "native._crypto.random_unit still does per draw."
        ),
    )


# ── The hash authority ──────────────────────────────────────────────────────
#
# Two per-request sites that hash through the platform's one hash helper: an
# API key hashed for lookup on every key-authenticated request, and a
# response's ETag computed from its body. Both are the shape the HMAC rows
# above measured on the other side of the same OpenSSL provider fetch.
_API_KEY_COVERS = ("hyperdjango/signing.py", "hyperdjango/native/_crypto.py")
_RESPONSE_ETAG_COVERS = ("hyperdjango/response.py", "hyperdjango/native/_crypto.py")
#: A body the size of a small JSON list response, so the ETag row reads the
#: helper's large-input branch and not only its short one.
ETAG_BODY_BYTES = 2048


def make_api_key_hash(_index: int) -> Callable[[int], None]:
    # A signed key is looked up by the SHA-256 of its decoded reference
    # (SignedAPIKeyMixin.reference_hash): this is that hash on an owned
    # reference of a key's length.
    reference = own_str("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGH").encode("utf-8")
    hash_key = sha256_hex

    def work(_i: int) -> None:
        hash_key(reference)

    return work


def make_response_etag(_index: int) -> Callable[[int], None]:
    response = Response(body=own_bytes(bytes(range(256)) * (ETAG_BODY_BYTES // 256)))

    def work(_i: int) -> None:
        response.set_etag()

    return work


@register
def _api_key_hash() -> ScalingWorkload:
    return ScalingWorkload(
        name="api_key_hash",
        area="identity",
        make_work=make_api_key_hash,
        description="the signed API-key lookup hash (SHA-256 of the decoded reference), every key-authenticated request",
        covers=_API_KEY_COVERS,
    )


@register
def _response_etag() -> ScalingWorkload:
    return ScalingWorkload(
        name="response_etag",
        area="identity",
        make_work=make_response_etag,
        description=f"Response.set_etag() over an owned {ETAG_BODY_BYTES}-byte body",
        covers=_RESPONSE_ETAG_COVERS,
    )


# ── The two identity objects a request builds through a base it cannot name ───
#
# ``PublicIDMixin.save`` and ``User.model_post_init`` both reach an
# implementation decided by the MRO of the concrete class they were composed
# into. Both used to reach it through a zero-argument ``super()``, which loads
# the method's ``__class__`` closure cell on every call — one object every
# thread in the process shares. These two rows price the hop.


class _StubbedWriteBase(TimestampMixin):
    """A model base whose ``save`` writes nothing.

    The public-id row measures the mixin reaching its base, not PostgreSQL. A
    real ``Model.save`` would put a round-trip in the loop and make the row a
    database measurement; this base returns on its first step, so the workload
    times the hop and the two attribute reads around it and nothing else.
    """

    class Meta:
        abstract = True

    async def save(self, db=None, *, update_fields=None, _using=None):
        return self


class _BenchPublicRow(PublicIDMixin, _StubbedWriteBase):
    """A model composed the way an application composes the public-id mixin."""

    class Meta:
        table = "bench_scaling_public_row"

    class PublicIDConfig:
        alphabet = ALPHABET
        strategy = IDStrategy.RANDOM
        entropy_bytes = 8

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


def make_public_id_mixin_save(_index: int) -> Callable[[int], None]:
    """``PublicIDMixin.save`` on a row that already has its id — an UPDATE.

    The row belongs to this thread, as a saved instance belongs to the request
    that built it. It is marked loaded so the public id is not regenerated per
    call: what is left is the mixin asking the MRO for the base ``save``, which
    is the property under test.
    """
    row = _BenchPublicRow(id=1 + _index, title="bench")
    row._loaded_from_db = True
    row.public_id = "abcdefgh"
    save = row.save

    def work(_i: int) -> None:
        drive_ready_coroutine(save())

    return work


def make_auth_user_construct(_index: int) -> Callable[[int], None]:
    """``User(...)`` — every hydrated account row and every account created.

    The constructor runs the model's validators and then ``model_post_init``,
    which canonicalises the username and the email so the unique constraint
    cannot hold two spellings of one name. The two strings are this thread's
    own, as a row's values are.
    """
    build = User
    username = own_str(f"bench-user-{_index}")
    email = own_str(f"bench{_index}@example.test")

    def work(_i: int) -> None:
        build(username=username, email=email)

    return work


class _BenchSignedSession(SignedSessionMixin, _StubbedWriteBase):
    """A session model composed the way an application composes the mixin."""

    class Meta:
        table = "bench_scaling_signed_session"

    class TokenConfig:
        keys = [SigningKey(secret=SECRET, version=1)]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(default=0)


def make_signed_session_save_route(_index: int) -> Callable[[int], None]:
    """``SignedSessionMixin.save`` on a row whose token already exists.

    Every write of a session row runs this: the mixin checks whether the raw
    token has been minted and then hands the write to whatever save the model
    composed. The row belongs to this thread and carries its token, so nothing
    is minted per call and what is timed is the check and the hop — the same
    subject as ``public_id_mixin_save`` beside it, on the other mixin a
    session-bearing request writes through. The base save writes nothing: the
    route through the mixin is the subject, not PostgreSQL.
    """
    row = _BenchSignedSession(id=1 + _index, user_id=_index)
    row._loaded_from_db = True
    row.token = own_str(f"bench-token-{_index}")
    save = row.save

    def work(_i: int) -> None:
        drive_ready_coroutine(save())

    return work


@register
def _public_id_mixin_save() -> ScalingWorkload:
    return ScalingWorkload(
        name="public_id_mixin_save",
        area="identity",
        make_work=make_public_id_mixin_save,
        description="PublicIDMixin.save reaching the base save of its model",
        covers=_PUBLIC_ID_COVERS,
    )


@register
def _signed_session_save_route() -> ScalingWorkload:
    return ScalingWorkload(
        name="signed_session_save_route",
        area="identity",
        make_work=make_signed_session_save_route,
        description="SignedSessionMixin.save reaching the base save of its model",
        covers=_SIGNING_COVERS,
    )


@register
def _auth_user_construct() -> ScalingWorkload:
    return ScalingWorkload(
        name="auth_user_construct",
        area="identity",
        make_work=make_auth_user_construct,
        description="a User built through model_post_init's canonicalisation",
        covers=("hyperdjango/auth/user.py",),
    )


# ── The organization layer's identity reads ─────────────────────────────────
#
# What an organization-scoped request asks about its caller: the guard chain a
# route declares (`Require.org_member()`, `.org_role(...)`,
# `.org_permission(...)`), the principal a handler reads (`current_principal`),
# the session's membership list decoded on first read, and — for a machine
# caller — the API-key middleware answering from its caches. Each thread's
# session, user and request are its own; the guard specs, the key middleware
# and its maps are the process's, as a served application has them.

register_org_requirements()

#: The chain a typical organization route declares, compiled once as
#: ``@guard(...)`` compiles it at decoration time.
_ORG_GUARD_SPEC = GuardSpec(
    requirements=(
        Require.org_member(),
        Require.org_role("admin"),
        Require.org_permission(ORG_PERMISSION),
    ),
    route_name="bench_org_chain",
)

#: The membership and role half of it, for a request acting in a CLAIMED
#: organization: a permission check there is denied by design (permissions are
#: materialized for the active organization only), so the claimed row leaves
#: it out rather than measure a refusal.
_ORG_CLAIMED_SPEC = GuardSpec(
    requirements=(Require.org_member(), Require.org_role("admin")),
    route_name="bench_org_claimed",
)

#: Memberships in the wide session: the claimed organization is the LAST one,
#: so a lookup that walks the list pays the whole walk.
ORG_WIDE_SESSION = 50


def make_org_guard_chain(_index: int) -> Callable[[int], None]:
    """The member/role/permission chain on the active organization, allowed."""
    set_tenant(1, kind=ORG_TENANT_TYPE)
    request = org_request(session_user(1))
    spec = _ORG_GUARD_SPEC
    evaluate = evaluate_guard

    def work(_i: int) -> None:
        drive_ready_coroutine(evaluate(request, spec))

    return work


def make_org_guard_claimed_50(_index: int) -> Callable[[int], None]:
    """The member/role chain on the last of fifty memberships, allowed."""
    set_tenant(ORG_WIDE_SESSION, kind=ORG_TENANT_TYPE)
    request = org_request(session_user(ORG_WIDE_SESSION))
    spec = _ORG_CLAIMED_SPEC
    evaluate = evaluate_guard

    def work(_i: int) -> None:
        drive_ready_coroutine(evaluate(request, spec))

    return work


def make_org_current_principal(_index: int) -> Callable[[int], None]:
    """``current_principal`` on a session request, which builds a principal per call."""
    set_tenant(1, kind=ORG_TENANT_TYPE)
    request = org_request(session_user(1))
    principal = current_principal

    def work(_i: int) -> None:
        principal(request)

    return work


def make_org_session_decode_50(_index: int) -> Callable[[int], None]:
    """A fifty-membership session wrapped and its membership list read once.

    ``SessionAuth`` builds a ``SessionUser`` per request and the first read of
    ``orgs`` decodes the organization half; the decode is cached on the
    instance, so a row that reused one user would measure a cache. The payload
    is this thread's own, as the store's decoded session is.
    """
    payload = session_payload(ORG_WIDE_SESSION)
    build = SessionUser

    def work(_i: int) -> None:
        build(payload).orgs  # noqa: B018 — the first read IS the measurement

    return work


#: ONE key middleware for the process, pinned the way a served chain pins each
#: link; its maps are its own business and stay ordinary. Explicit lifetimes,
#: so no entry expires inside a measurement and sends the hit to the database.
_ORG_KEY_AUTH = immortal(
    OrgAPIKeyAuth(
        model=OrgAPIKeyMixin, cache_ttl_seconds=3600.0, roles_ttl_seconds=3600.0
    )
)

#: The organization the shared key belongs to, and its presented string.
_SHARED_KEY_ORG = 1
_SHARED_RAW_KEY = "hk_org_shared_0123456789abcdefghijklmnopqrstuvwxyz"
warm_api_key(_ORG_KEY_AUTH, _SHARED_RAW_KEY, "ref-shared", _SHARED_KEY_ORG)


def _make_org_api_key_hit(raw_key: str) -> Callable[[int], None]:
    """One key-authenticated request through the middleware, answered from cache."""
    request = org_request(None, {"authorization": f"Bearer {raw_key}"})
    response = Response(body=own_bytes(b'{"ok":true}'), status=200)
    middleware = _ORG_KEY_AUTH

    async def call_next(_request: Request) -> Response:
        return response

    def work(_i: int) -> None:
        drive_ready_coroutine(middleware(request, call_next))

    return work


def make_org_api_key_hit_shared(_index: int) -> Callable[[int], None]:
    """Every thread presents the SAME key, so every hit returns the same entry."""
    return _make_org_api_key_hit(_SHARED_RAW_KEY)


def make_org_api_key_hit_own(index: int) -> Callable[[int], None]:
    """Each thread presents its own key, warmed for its own organization.

    The control for the shared row: the same middleware and the same maps, but
    a hit hands this thread an entry no other thread reads.
    """
    org_id = 100 + index
    raw_key = f"hk_org_own_{index:04d}_0123456789abcdefghijklmnopqrstuvwxyz"
    warm_api_key(_ORG_KEY_AUTH, raw_key, f"ref-own-{index}", org_id)
    return _make_org_api_key_hit(raw_key)


_ORG_GUARD_COVERS = ("hyperdjango/orgs/guard.py", "hyperdjango/orgs/principal.py")
_ORG_API_KEY_COVERS = (
    "hyperdjango/auth/key_auth.py",
    "hyperdjango/orgs/api_keys.py",
    "hyperdjango/ttlcache.py",
)


@register
def _org_guard_chain() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_guard_chain",
        area="identity",
        make_work=make_org_guard_chain,
        description="org_member + org_role + org_permission through evaluate_guard, allowed",
        covers=_ORG_GUARD_COVERS,
    )


@register
def _org_guard_claimed_50() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_guard_claimed_50",
        area="identity",
        make_work=make_org_guard_claimed_50,
        description="org_member + org_role on the last of fifty memberships, allowed",
        covers=_ORG_GUARD_COVERS,
    )


@register
def _org_current_principal() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_current_principal",
        area="identity",
        make_work=make_org_current_principal,
        description="current_principal() building an OrgPrincipal for a session request",
        covers=("hyperdjango/orgs/context.py", "hyperdjango/orgs/principal.py"),
    )


@register
def _org_session_decode_50() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_session_decode_50",
        area="identity",
        make_work=make_org_session_decode_50,
        description="SessionUser over a fifty-membership session, orgs read once",
        covers=("hyperdjango/auth/user.py",),
    )


@register
def _org_api_key_hit_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_api_key_hit_shared",
        area="identity",
        make_work=make_org_api_key_hit_shared,
        description="OrgAPIKeyAuth on a cached key, the same key from every thread",
        covers=_ORG_API_KEY_COVERS,
    )


@register
def _org_api_key_hit_own() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_api_key_hit_own",
        area="identity",
        make_work=make_org_api_key_hit_own,
        description="OrgAPIKeyAuth on a cached key, each thread its own key",
        covers=_ORG_API_KEY_COVERS,
    )


# ── The user-owned key middleware ────────────────────────────────────────────
#
# The same shared machinery as the organization rows above, specialised for a
# key that acts as its owning platform user. Warmed the way a first request
# leaves it: the raw string's reference hash, the verified key, and the
# owner's authority. ``last_touch`` is infinite so the per-minute
# ``last_used_at`` write never comes due inside a measurement.

_USER_KEY_AUTH = immortal(
    UserAPIKeyAuth(
        model=UserAPIKeyMixin, cache_ttl_seconds=3600.0, roles_ttl_seconds=3600.0
    )
)
_USER_KEY_OWNER = 7
_USER_SHARED_RAW_KEY = "hk_user_shared_0123456789abcdefghijklmnopqrstuvwxyz"


def _warm_user_key(raw_key: str, reference_hash: str, key_id: int) -> None:
    verified = _UserVerifiedKey(
        key_id=key_id,
        user_id=_USER_KEY_OWNER,
        scopes=frozenset({"*"}),
        expires_at=None,
        last_touch=float("inf"),
    )
    authority = _OwnerAuthority(
        username=own_str("staff-owner"),
        email=own_str("owner@example.com"),
        groups=frozenset({"staff"}),
        permissions=frozenset({"post.change_post", "change_post"}),
        active=True,
    )
    middleware = _USER_KEY_AUTH
    drive_ready_coroutine(middleware._raw_hashes.get(raw_key, lambda: reference_hash))
    drive_ready_coroutine(middleware._verified.get(reference_hash, lambda: verified))
    drive_ready_coroutine(middleware._roles.get(_USER_KEY_OWNER, lambda: authority))


_warm_user_key(_USER_SHARED_RAW_KEY, "user-ref-shared", 1)


def _make_user_api_key_hit(raw_key: str) -> Callable[[int], None]:
    """One key-authenticated request through the middleware, answered from cache."""
    request = org_request(None, {"authorization": f"Bearer {raw_key}"})
    response = Response(body=own_bytes(b'{"ok":true}'), status=200)
    middleware = _USER_KEY_AUTH

    async def call_next(_request: Request) -> Response:
        return response

    def work(_i: int) -> None:
        drive_ready_coroutine(middleware(request, call_next))

    return work


def make_user_api_key_hit_shared(_index: int) -> Callable[[int], None]:
    """Every thread presents the SAME user key."""
    return _make_user_api_key_hit(_USER_SHARED_RAW_KEY)


def make_user_api_key_hit_own(index: int) -> Callable[[int], None]:
    """Each thread presents its own key of the same owner — the control."""
    raw_key = f"hk_user_own_{index:04d}_0123456789abcdefghijklmnopqrstuvwxyz"
    _warm_user_key(raw_key, f"user-ref-own-{index}", 100 + index)
    return _make_user_api_key_hit(raw_key)


_USER_API_KEY_COVERS = (
    "hyperdjango/auth/key_auth.py",
    "hyperdjango/auth/user_api_keys.py",
    "hyperdjango/ttlcache.py",
)


@register
def _user_api_key_hit_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="user_api_key_hit_shared",
        area="identity",
        make_work=make_user_api_key_hit_shared,
        description="UserAPIKeyAuth on a cached key, the same key from every thread",
        covers=_USER_API_KEY_COVERS,
    )


@register
def _user_api_key_hit_own() -> ScalingWorkload:
    return ScalingWorkload(
        name="user_api_key_hit_own",
        area="identity",
        make_work=make_user_api_key_hit_own,
        description="UserAPIKeyAuth on a cached key, each thread its own key",
        covers=_USER_API_KEY_COVERS,
    )


# ── A guarded route, called the way dispatch calls it ────────────────────────
#
# The rows above drive `evaluate_guard` directly with a spec they built. What a
# served application runs is the handler `@guard(...)` returned: it reads the
# route's spec and handler, evaluates the chain, stores the context on the
# request and awaits the handler. These rows call that returned handler the
# way the native dispatch calls it — `handler(request)` — so whatever the
# decorator reads per request is in the curve. The handlers answer with one
# pre-built response, so the rows price the guard and not a body.

_GUARD_ROUTE_RESPONSE = immortal(Response(body=b'{"ok":true}', status=200))

#: The permission and the role the guarded rows ask for; the user carries both.
_GUARD_PERMISSION = "edit_user"
_GUARD_ROLE = "editor"


@guard(Require.authenticated())
async def _guarded_authenticated(request: Request) -> Response:
    return _GUARD_ROUTE_RESPONSE


@guard(Require.authenticated(), Require.permission(_GUARD_PERMISSION))
async def _guarded_permission(request: Request) -> Response:
    return _GUARD_ROUTE_RESPONSE


@guard(Require.role(_GUARD_ROLE))
async def _guarded_role(request: Request) -> Response:
    return _GUARD_ROUTE_RESPONSE


@guard(Require.staff())
async def _guarded_staff(request: Request) -> Response:
    return _GUARD_ROUTE_RESPONSE


@guard(Require.authenticated(), Require.superuser())
async def _guarded_superuser(request: Request) -> Response:
    return _GUARD_ROUTE_RESPONSE


@guard(
    Require.org_member(),
    Require.org_role("admin"),
    Require.org_permission(ORG_PERMISSION),
)
async def _guarded_org_chain(request: Request) -> Response:
    return _GUARD_ROUTE_RESPONSE


def _guard_route_request(index: int) -> Request:
    """This thread's request, carrying a user every built-in guard allows."""
    user = SessionUser(
        {
            "id": index + 1,
            "username": own_str("bench-user"),
            "groups": [own_str(_GUARD_ROLE), own_str("staff"), own_str("superuser")],
            "permissions": [own_str(_GUARD_PERMISSION)],
        }
    )
    return org_request(user)


def make_guard_route_authenticated(index: int) -> Callable[[int], None]:
    """``@guard(Require.authenticated())`` around a handler, allowed."""
    request = _guard_route_request(index)
    handler = _guarded_authenticated
    drive = drive_ready_coroutine

    def work(_i: int) -> None:
        drive(handler(request))

    return work


def make_guard_route_permission(index: int) -> Callable[[int], None]:
    """``@guard(authenticated, permission)`` around a handler, allowed."""
    request = _guard_route_request(index)
    handler = _guarded_permission
    drive = drive_ready_coroutine

    def work(_i: int) -> None:
        drive(handler(request))

    return work


def make_guard_routes_mixed(index: int) -> Callable[[int], None]:
    """Five guarded routes in turn, every guard passing.

    A serving thread dispatches through a different route on almost every
    request, so whatever the decorator or the evaluator reads per route is read
    off a different route each call; a single-route row keeps one route's
    reads warm and would hide that.
    """
    request = _guard_route_request(index)
    authenticated = _guarded_authenticated
    permission = _guarded_permission
    role = _guarded_role
    staff = _guarded_staff
    superuser = _guarded_superuser
    drive = drive_ready_coroutine

    def work(_i: int) -> None:
        drive(authenticated(request))
        drive(permission(request))
        drive(role(request))
        drive(staff(request))
        drive(superuser(request))

    return work


def make_org_guard_route(_index: int) -> Callable[[int], None]:
    """The member/role/permission chain through the ``@guard`` handler, allowed."""
    set_tenant(1, kind=ORG_TENANT_TYPE)
    request = org_request(session_user(1))
    handler = _guarded_org_chain
    drive = drive_ready_coroutine

    def work(_i: int) -> None:
        drive(handler(request))

    return work


_GUARD_ROUTE_COVERS = (
    "hyperdjango/guard/decorator.py",
    "hyperdjango/guard/evaluator.py",
    "hyperdjango/guard/principals.py",
    "hyperdjango/guard/requirements.py",
    "hyperdjango/guard/types.py",
)


@register
def _guard_route_authenticated() -> ScalingWorkload:
    return ScalingWorkload(
        name="guard_route_authenticated",
        area="identity",
        make_work=make_guard_route_authenticated,
        description="a @guard(Require.authenticated()) handler called, allowed",
        covers=_GUARD_ROUTE_COVERS,
    )


@register
def _guard_route_permission() -> ScalingWorkload:
    return ScalingWorkload(
        name="guard_route_permission",
        area="identity",
        make_work=make_guard_route_permission,
        description="a @guard(authenticated, permission) handler called, allowed",
        covers=_GUARD_ROUTE_COVERS,
    )


@register
def _guard_routes_mixed() -> ScalingWorkload:
    return ScalingWorkload(
        name="guard_routes_mixed",
        area="identity",
        make_work=make_guard_routes_mixed,
        description="five @guard handlers (authenticated/permission/role/staff/superuser) in turn",
        covers=_GUARD_ROUTE_COVERS,
        ops_per_call=5,
    )


@register
def _org_guard_route() -> ScalingWorkload:
    return ScalingWorkload(
        name="org_guard_route",
        area="identity",
        make_work=make_org_guard_route,
        description="org_member + org_role + org_permission through the @guard handler, allowed",
        covers=(*_ORG_GUARD_COVERS, "hyperdjango/guard/decorator.py"),
    )
