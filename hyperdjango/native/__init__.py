"""
Native acceleration module.

Uses the unified _hyperdjango_native Zig extension (which bundles
SIMD validation, pg.zig database, and HTTP server/router).

The native extension is ALWAYS required — build with:
    uv run hyper-build
"""

# ruff: noqa: F401  — public API re-exports

import html as _html_stdlib

import hyperdjango._hyperdjango_native as _native

# --- Build mode ---
#: The Zig optimize mode this extension was compiled with: ``"Debug"``,
#: ``"ReleaseSafe"``, ``"ReleaseFast"`` or ``"ReleaseSmall"``. ONE native answer
#: to how the extension was built — a second entry point returning only "is it a
#: release" said strictly less and could disagree with this one about
#: ReleaseSafe, which is a release whose purpose is Zig's safety checks rather
#: than speed.
build_mode: str = _native._build_mode()
is_release_build: bool = build_mode != "Debug"

# --- JSON ---
fast_json_loads = _native.json_loads_native
fast_json_dumps = _native.json_dumps_native
# The document a json/jsonb parameter is bound as: a NaN, bytes or a non-str key
# is a ValueError naming it (the bind-mode rules), not a token the column refuses.
json_dumps_bind = _native.json_dumps_bind

# --- String ops (SIMD-accelerated) ---
_html_escape_native = _native.html_escape_native


def html_escape(text: str) -> str:
    """``text`` with ``& < > " '`` escaped (the apostrophe as ``&#x27;``):
    the platform's ONE HTML escaper -- forms, the admin, the debug pages, the
    OpenAPI page, mail bodies and the template bridge all call it (gate:
    tests/test_html_escape_one_owner.py). Equal to ``html.escape(text)`` for
    every string.

    The SIMD escaper reads UTF-8, and a string holding a lone surrogate (a
    name the OS decoded with ``surrogateescape``, a JSON ``\\ud800`` escape)
    has none: that string is escaped by the same rules character by
    character, never refused -- a debug page or a re-rendered form must show
    what it was given."""
    try:
        return _html_escape_native(text)
    except UnicodeEncodeError:
        return _html_stdlib.escape(text, quote=True)


url_encode = _native.url_encode_native
url_decode = _native.url_decode_native
# The octets themselves: url_decode refuses bytes that are not UTF-8 rather
# than reading them as Latin-1, so a caller that needs raw bytes asks for them.
url_decode_bytes = _native.url_decode_bytes_native
parse_query_string = _native.parse_query_string_native


def parse_cookies(header):
    """Parse a Cookie header (``str``: the Latin-1 image of its octets, as
    every server hands a header) into a dict.

    The parser reads the header's OCTETS, so a UTF-8 value sent raw reads as
    the text it spells, not as its Latin-1 mojibake. A pair whose name or
    percent-decoded value is not UTF-8 text is dropped: absent, never a value,
    and never a refusal. An attacker who plants ``junk=%80`` from any same-site
    page can neither deny the request nor change how a sibling reads (every
    other pair decodes exactly as it would alone).

    A header holding a character above U+00FF did not come off a wire (an
    in-process caller wrote it as text), so its text is the value: it is read
    as UTF-8.
    """
    try:
        octets = header.encode("latin-1")
    except UnicodeEncodeError:
        octets = header.encode("utf-8", "surrogateescape")
    return _native.parse_cookies_native(octets)


# --- Base encoding (arbitrary-base int↔string) ---
base_encode = _native.base_encode_native
base_decode = _native.base_decode_native

# --- Base encoding, bytes at both ends ---
# Everything the platform base62-encodes is bytes — a token's obfuscated
# payload, its truncated HMAC, a random identifier — and the Python integer in
# between was pure overhead: `int.from_bytes` is a classmethod reached by name
# on the `int` TYPE, so every call walks a type dictionary and allocates a bound
# method, and measured at width that one line ran BACKWARDS. These take and give
# the bytes instead. A value is big-endian, leading zero bytes carry no
# magnitude, and a decode answers in minimal form — the same reading
# `int.from_bytes(data, "big")` and `int.to_bytes` give.
base_encode_bytes = _native.base_encode_bytes_native
base_decode_bytes = _native.base_decode_bytes_native

# The widest encoded form any of the four entry points above will write or
# accept, in digits. All four refuse a value that needs more, so a module that
# builds a value FOR them — the signed-token format is the one that does — has
# to size its own payload against this number, or its own "too large" refusal
# lands somewhere other than the converter's and a caller one byte past the
# real limit is told the wrong thing by the wrong layer. The extension
# publishes it from the constant the refusal itself is written against, so a
# consumer reads one number rather than a copy that can drift.
#
# Not in `__all__` for the same reason as the lifetime primitives below: its
# consumer is a platform module, not an application. It is importable by name,
# which is all a module binding it once at import needs.
base_max_digits: int = _native.BASE_MAX_DIGITS

# --- Cryptographic randomness ---
# A token's salt, a random public identifier, the padding that hides a payload's
# size. `secrets.token_bytes` asks the operating system per call, and the kernel
# entropy path is a shared resource: eight bytes a call held twelve per cent of
# the machine's control across twenty-four threads and LOST throughput as
# threads were added. This draws from a generator that belongs to the calling
# thread — ChaCha with fast key erasure, seeded once per thread from the
# operating system, no syscall and nothing shared on the path after that. Every
# byte is fresh output of a cryptographic generator, no byte is handed out
# twice, and no output says anything about any other. One call gives at most
# 4096 bytes; a caller wanting more asks again.
random_bytes = _native.random_bytes_native

# --- XOR (SIMD-accelerated, repeating mask) ---
xor_bytes = _native.xor_bytes_native

# --- Process-lifetime objects (see hyperdjango/immortal.py for the rules) ---
# Pinning an object takes its reference count out of every read, which is what
# lets twenty-four threads read a settings or route table without contending.
_immortalize = _native._immortalize
_is_immortal = _native._is_immortal

# --- Per-thread state (see hyperdjango/threadstate.py for slot allocation) ---
# THE hot read is `_tls_get(_SLOT)` with this name bound at a module's top: one
# C call into the calling thread's own storage, no Python container, no shared
# reference count anywhere on the path.
_tls_get = _native._tls_get
_tls_set = _native._tls_set
_tls_flag_enter = _native._tls_flag_enter
_tls_flag_exit = _native._tls_flag_exit
_tls_capacity = _native._tls_capacity

# --- Process-wide high-water marks (see hyperdjango/generations.py) ---
# A mark every thread reads without a shared Python object: one acquire load.
_watermark_alloc = _native._watermark_alloc
_watermark_raise = _native._watermark_raise
_watermark_read = _native._watermark_read

# --- Crypto: passwords (argon2-cffi), digests and random draws ---
# Single source of truth in _crypto.py, the platform's hash and entropy
# authority (gates: scripts/test_hash_authority.py,
# scripts/test_entropy_authority.py). An application -- a bundled service --
# reaches it through these public names, never the private module
# (tests/test_no_private_platform_names_in_services.py).
from hyperdjango.native._crypto import (
    hash_password,
    md5_hex_truncated,
    needs_rehash,
    random_uniform,
    sha256_bytes,
    sha256_hex,
    sha256_hex_truncated,
    token_hex,
    token_urlsafe,
    verify_password,
)

__all__ = [
    "fast_json_dumps",
    "fast_json_loads",
    "html_escape",
    "url_encode",
    "url_decode",
    "url_decode_bytes",
    "parse_query_string",
    "parse_cookies",
    "base_encode",
    "base_decode",
    "base_encode_bytes",
    "base_decode_bytes",
    "random_bytes",
    "xor_bytes",
    "hash_password",
    "verify_password",
    "md5_hex_truncated",
    "random_uniform",
    "sha256_bytes",
    "sha256_hex",
    "sha256_hex_truncated",
    "token_hex",
    "token_urlsafe",
    "build_mode",
    "is_release_build",
]
# The lifetime primitives above are deliberately NOT in __all__. Each keeps the
# native layer's underscore spelling because its caller is a platform module
# rather than an application — hyperdjango.immortal and
# hyperdjango.threadstate are the public surface — and __all__ here is the
# public one. They are still importable by name, which is the whole point:
# `from hyperdjango.native import _tls_get` at a module's top is the hot-read
# idiom, and it has to be a name a module binds once.

# Every callable this module binds is process-lifetime by construction — the
# extension's own function objects, bound once at import — and every consumer
# of the idiom above loads one of these names per call. An unpinned module
# global costs a contended reference count on each load, so the pin belongs
# here, once, rather than in each consumer: pinning `_tls_get`/`_tls_set` at
# one call site alone moved that site's read from 64.9 M/s to 68.2 M/s across
# eight threads, and a consumer that forgot would give the difference back.
# `hyperdjango.immortal` is built on top of this module, so the pin goes
# through the raw native rather than the facade.
for _binding in (
    fast_json_loads,
    fast_json_dumps,
    json_dumps_bind,
    html_escape,
    url_encode,
    url_decode,
    url_decode_bytes,
    parse_query_string,
    parse_cookies,
    base_encode,
    base_decode,
    base_encode_bytes,
    base_decode_bytes,
    random_bytes,
    xor_bytes,
    _immortalize,
    _is_immortal,
    _tls_get,
    _tls_set,
    _tls_flag_enter,
    _tls_flag_exit,
    _tls_capacity,
    _watermark_alloc,
    _watermark_raise,
    _watermark_read,
    hash_password,
    needs_rehash,
    verify_password,
    build_mode,
    # The native UTC clock. Its consumers bind it straight off the extension
    # (``from hyperdjango._hyperdjango_native import _time_utc_datetime``), so
    # it has no name here — but it is the same function object, and pinning it
    # here covers every one of them. ``TimestampMixin`` reads it on every save
    # of every model, where an unpinned extension function is a reference
    # count all saving threads share.
    _native._time_utc_datetime,
):
    _native._immortalize(_binding)
del _binding
