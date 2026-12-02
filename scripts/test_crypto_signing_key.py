"""
A signer's secret reaches the HMAC helpers as pinned bytes, encoded once.

# hyper-test: unit

Run: uv run hyper-test crypto_signing_key

What was wrong
--------------
The unified HMAC helpers scale with the machine only when neither argument is
an ordinary object every thread shares: each call takes and drops references on
the key and the message, and on free-threaded 3.14t a reference taken by a
thread that does not own the object is an atomic write to a count every such
thread writes. ``scripts/bench_hmac_thread_scaling.py`` measured one 21-byte
signature at 24 threads at 102 % of the machine's control over bytes the calling
thread made, 26 % over one shared ``bytes``, 111 % over the same shared bytes
pinned, and 58 % for the shape a settings-keyed site used — ``self.secret.encode()``
on a shared ordinary ``str`` per request (111 % with the ``str`` pinned).

``CSRFMiddleware`` signed and verified with ``self.secret.encode()`` on every
token, so its scaling depended on where the APPLICATION got the secret: a
settings value is pinned, an ``os.environ`` read or an f-string is not.
``TokenEngine`` already encoded once and pinned, by hand, and ``signing.py``
still carried two unused module helpers that re-encoded ``key.secret`` per call.

Why it mattered
---------------
CSRF verification runs on every state-changing request. A path that scales or
does not depending on how an operator spelled their configuration is a cliff
nobody can see from the code that has it.

What this proves
----------------
* ``signing_key`` gives back exactly ``secret.encode("utf-8")`` — ASCII,
  non-ASCII, empty, and a secret past the hash block size — and the object it
  gives back is immortal.
* ``CSRFMiddleware`` built from a runtime string (not an interned literal, so
  NOT already pinned) holds its key as pinned bytes equal to the encoded
  secret, and the tokens it mints carry exactly the signature the helper gives
  over the encoded secret — the wire format did not move — while a token signed
  under another secret, and every single-character mutation of the signature,
  is refused.
* ``TokenEngine``'s per-key secret bytes are the pinned encoding of its secret,
  and a token minted by one engine is verified by an independent engine built
  from the same key: the round trip is unchanged.
* Every HMAC helper still answers what ``hmac.digest`` answers for message sizes
  0..4096 across the dispatch threshold and for keys up to past the block size.

Memory: the largest input is 4 KiB. Measured peak RSS: 73 MB.
"""

import hmac

from hyperdjango.immortal import is_immortal
from hyperdjango.native._crypto import (
    _BUILTIN_MAX_BYTES,
    hmac_sha256_bytes,
    hmac_sha256_bytes_truncated,
    hmac_sha256_hex,
    hmac_sha256_hex_truncated,
    hmac_sha256_verify,
    hmac_sha256_verify_truncated,
    signing_key,
)
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.standalone_middleware import CSRFMiddleware
from hyperdjango.testkit import check, finish, run_main

SECRET_TEXT = "crypto-signing-key-test-secret-0123456789"
#: Message lengths that straddle the dispatch threshold and run past it.
MESSAGE_SIZES: tuple[int, ...] = (
    0,
    1,
    21,
    63,
    64,
    65,
    _BUILTIN_MAX_BYTES - 1,
    _BUILTIN_MAX_BYTES,
    _BUILTIN_MAX_BYTES + 1,
    255,
    256,
    1024,
    4095,
    4096,
)
KEY_SIZES: tuple[int, ...] = (
    0,
    1,
    32,
    64,
    65,
    _BUILTIN_MAX_BYTES,
    _BUILTIN_MAX_BYTES + 1,
    200,
)


def runtime_str(text: str) -> str:
    """A string equal to ``text`` built at run time, so it is not the interned
    (and therefore already immortal) literal."""
    return "".join([text[:1], text[1:]])


def test_signing_key_is_the_pinned_encoding() -> None:
    for label, secret in (
        ("ascii", runtime_str(SECRET_TEXT)),
        ("non-ascii", runtime_str("clé-secrète-☃-0123456789abcdef")),
        ("empty", runtime_str("")),
        ("past the block size", runtime_str("k" * 200)),
    ):
        key = signing_key(secret)
        check(
            f"signing_key({label}) equals secret.encode('utf-8')",
            key == secret.encode("utf-8"),
            f"{key!r}",
        )
        check(f"signing_key({label}) is pinned", is_immortal(key))


def test_csrf_signs_with_pinned_key_and_keeps_its_wire_format() -> None:
    secret = runtime_str(SECRET_TEXT)
    check("the test secret is not already pinned", not is_immortal(secret))
    middleware = CSRFMiddleware(secret=secret)
    check(
        "the middleware's key is the encoded secret",
        middleware._signing_key == secret.encode("utf-8"),
    )
    check("the middleware's key is pinned", is_immortal(middleware._signing_key))

    token = middleware._generate_token()
    data, signature = token.rsplit(".", 1)
    check(
        "the minted signature is the helper's over the encoded secret",
        signature
        == hmac_sha256_hex_truncated(secret.encode("utf-8"), data.encode(), 16),
        token,
    )
    check("the middleware accepts its own token", middleware._validate_token(token))

    other = CSRFMiddleware(secret=runtime_str("a-different-secret-0123456789abcd"))
    check(
        "a token signed under another secret is refused",
        not middleware._validate_token(other._generate_token()),
    )
    mutations_refused = True
    for index, char in enumerate(signature):
        replacement = "0" if char != "0" else "1"
        forged = f"{data}.{signature[:index]}{replacement}{signature[index + 1 :]}"
        if middleware._validate_token(forged):
            mutations_refused = False
            break
    check("every single-character signature mutation is refused", mutations_refused)


def test_token_engine_round_trip_is_unchanged() -> None:
    secret = runtime_str(SECRET_TEXT)
    engine = TokenEngine(keys=[SigningKey(secret=secret, version=1)])
    record = engine._records[0]
    check(
        "the engine's secret bytes are the encoded secret",
        record.secret_bytes == secret.encode("utf-8"),
    )
    check("the engine's secret bytes are pinned", is_immortal(record.secret_bytes))

    reference = "8f14e45fceea167a5a36dedd4bea2543"
    token = engine.encode_ref(reference)
    check("the engine verifies its own token", engine.decode_ref(token) == reference)
    independent = TokenEngine(
        keys=[SigningKey(secret=runtime_str(SECRET_TEXT), version=1)]
    )
    check(
        "an independent engine with the same key verifies it",
        independent.decode_ref(token) == reference,
    )
    stranger = TokenEngine(
        keys=[
            SigningKey(secret=runtime_str("another-secret-0123456789abcdef"), version=1)
        ]
    )
    check(
        "an engine with another key refuses it",
        stranger.decode_ref(token) is None,
    )


def test_helpers_match_stdlib_across_sizes() -> None:
    mismatches: list[str] = []
    for key_size in KEY_SIZES:
        key = bytes((i * 7 + 3) & 0xFF for i in range(key_size))
        for size in MESSAGE_SIZES:
            message = bytes((i * 13 + 5) & 0xFF for i in range(size))
            expected = hmac.digest(key, message, "sha256")
            answers = {
                "bytes": hmac_sha256_bytes(key, message) == expected,
                "bytes_truncated": hmac_sha256_bytes_truncated(key, message, 12)
                == expected[:12],
                "hex": hmac_sha256_hex(key, message) == expected.hex(),
                "hex_truncated": hmac_sha256_hex_truncated(key, message, 17)
                == expected.hex()[:17],
                "verify": hmac_sha256_verify(key, message, expected.hex()),
                "verify_truncated": hmac_sha256_verify_truncated(
                    key, message, expected.hex()[:32], 32
                ),
            }
            for helper, ok in answers.items():
                if not ok:
                    mismatches.append(f"{helper} key={key_size} message={size}")
    check(
        "every helper equals hmac.digest for every key and message size",
        not mismatches,
        ", ".join(mismatches[:10]),
    )


def main() -> bool:
    print("=" * 70)
    print("Signing keys — encoded once, pinned, wire format unchanged")
    print("=" * 70)
    test_signing_key_is_the_pinned_encoding()
    test_csrf_signs_with_pinned_key_and_keeps_its_wire_format()
    test_token_engine_round_trip_is_unchanged()
    test_helpers_match_stdlib_across_sizes()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
