"""
Every unified HMAC helper answers what HMAC-SHA256 answers, from either backend.

# hyper-test: unit

Run: uv run hyper-test crypto_helper_shape

What was wrong
--------------
The six ``hyperdjango.native._crypto`` helpers are the single source of truth
for HMAC signing across the platform — session cookies, API keys, public ids,
REST cursors, CSRF tokens and password-reset links all end up in one of them.
They called OpenSSL through ``hmac.digest`` for every input, and
``benchmarks.scaling`` measured what that costs a server that signs on every
request: the short-message call sat on a ceiling of about 1.1 M calls/sec
whether eight threads or twenty-four were asking, against a control that scales
8.4x and 11.5x. The bisection ruled out everything on the Python side (how the
helper is reached, whether its inputs are shared, the digestmod spelling, the
``.hex()`` step) and then found the ceiling by asking the same call to hash a
64 KiB message instead of a short one: that scales at 82-88% of control. The
hashing is parallel; OpenSSL's fixed per-call provider fetch is not.

CPython's other HMAC implementation, the bundled HACL* one behind
``_hmac.compute_digest``, has no such fixed cost and scales — 2.74 M/s on eight
threads and 5.56 M/s on twenty-four — but hashes several times slower per byte.
So the helpers now dispatch on length: short key and message take the backend
that scales, anything longer takes the one that hashes fast.

Why it mattered
---------------
A dispatch means two implementations can now disagree, and a signature that
disagrees with itself is an authentication failure: a token minted on the short
path and verified on the long one would be rejected, and a truncated signature
that differed by one byte would let a forgery through. The value of the
threshold is a performance decision; that both sides of it produce the same
bytes is a correctness one, and this file is what holds it.

What this proves
----------------
Every check asserts an OUTCOME — the bytes or the string a caller gets back.

* **Parity with the reference, on both sides of the threshold.** Each helper is
  compared against ``hmac.new(key, message, "sha256")``, the implementation
  nothing in this module shares code with, over inputs that straddle the
  threshold exactly (one byte under, exactly on it, one byte over) and over
  hostile shapes: an empty key, an empty message, a key longer than the hash
  block, bytes that are not valid UTF-8, and a message far larger than any the
  platform produces.
* **The two backends agree.** For every input at or below the threshold both
  backends are called directly and their digests compared, so a future change
  to the threshold cannot silently split the platform's signatures in two.
* **The dispatch actually happens.** The module's backend bindings are replaced
  with counting wrappers: a short input must reach the built-in and a long one
  OpenSSL. Reverting the dispatch to a single backend fails these by count.
* **Verification stays constant-time in shape.** Both verify helpers return the
  comparison of ``hmac.compare_digest`` — asserted on the source — and both
  accept the signature their own hex helper produces while rejecting every
  single-character mutation of it.
* **The backend bindings are pinned.** They are read from module scope on every
  signature, which is the shared reference count the dispatch exists to avoid.

Reverting the fix fails this: put ``hmac.digest`` back in all six helpers and
the dispatch checks fail by name (the built-in is never called); change the
threshold without checking the backends against each other and the agreement
checks fail on the inputs that moved across it.

Memory: the largest single input is 256 KiB, built once and reused, which is
the platform's ceiling for one test input. It is three orders of magnitude past
the dispatch threshold, which is what the check needs it for.

Measured peak RSS: 55 MB.
"""

import hashlib
import hmac
import inspect
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango.immortal import is_immortal
from hyperdjango.native import _crypto
from hyperdjango.native._crypto import (
    _BUILTIN_MAX_BYTES,
    hmac_sha256_bytes,
    hmac_sha256_bytes_truncated,
    hmac_sha256_hex,
    hmac_sha256_hex_truncated,
    hmac_sha256_verify,
    hmac_sha256_verify_truncated,
)
from hyperdjango.testkit import check, finish, run_main

#: One input, well past the dispatch threshold, built once.
LARGE_MESSAGE_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class Case:
    """One (key, message) pair and what makes it worth signing."""

    label: str
    key: bytes
    message: bytes

    @property
    def takes_builtin(self) -> bool:
        """True when the length dispatch sends this pair to the built-in."""
        return (
            len(self.message) <= _BUILTIN_MAX_BYTES
            and len(self.key) <= _BUILTIN_MAX_BYTES
        )


def reference_digest(key: bytes, message: bytes) -> bytes:
    """HMAC-SHA256 through the object API, which shares no code with the helpers."""
    return hmac.new(key, message, hashlib.sha256).digest()


def cases() -> tuple[Case, ...]:
    """Inputs that straddle the threshold and the hostile shapes around it."""
    under = _BUILTIN_MAX_BYTES - 1
    over = _BUILTIN_MAX_BYTES + 1
    return (
        Case("typical public id", b"public-id-secret", b"books:4271"),
        Case("empty message", b"a-key", b""),
        Case("empty key", b"", b"books:4271"),
        Case("empty key and message", b"", b""),
        Case("one byte under the threshold", b"a-key", b"m" * under),
        Case("exactly the threshold", b"a-key", b"m" * _BUILTIN_MAX_BYTES),
        Case("one byte over the threshold", b"a-key", b"m" * over),
        Case("key exactly the threshold", b"k" * _BUILTIN_MAX_BYTES, b"short"),
        Case("key one byte over the threshold", b"k" * over, b"short"),
        Case("key past the hash block size", b"k" * 200, b"short"),
        Case("not valid utf-8", b"\xff\xfe key", b"\x00\x80\xff payload"),
        Case("non-ascii text", "clé-secrète".encode(), "málaga ☃".encode()),
        Case("large message", b"a-key", b"L" * LARGE_MESSAGE_BYTES),
    )


def test_every_helper_matches_the_reference() -> None:
    """Each helper's answer is the reference HMAC, on every input shape."""
    for case in cases():
        expected = reference_digest(case.key, case.message)
        check(
            f"bytes: {case.label}",
            hmac_sha256_bytes(case.key, case.message) == expected,
            f"{hmac_sha256_bytes(case.key, case.message)!r} != {expected!r}",
        )
        check(
            f"hex: {case.label}",
            hmac_sha256_hex(case.key, case.message) == expected.hex(),
        )
        for n in (1, 8, 16, 32):
            check(
                f"bytes truncated to {n}: {case.label}",
                hmac_sha256_bytes_truncated(case.key, case.message, n) == expected[:n],
            )
        for n_hex in (1, 2, 15, 16, 31, 64):
            check(
                f"hex truncated to {n_hex}: {case.label}",
                hmac_sha256_hex_truncated(case.key, case.message, n_hex)
                == expected.hex()[:n_hex],
            )


def test_both_backends_agree() -> None:
    """Below the threshold, the two implementations produce the same bytes."""
    for case in cases():
        if not case.takes_builtin:
            continue
        builtin = _crypto._builtin_digest(case.key, case.message, "sha256")
        openssl = _crypto._openssl_digest(case.key, case.message, "sha256")
        check(
            f"backends agree: {case.label}",
            builtin == openssl == reference_digest(case.key, case.message),
            f"builtin {builtin.hex()} vs openssl {openssl.hex()}",
        )


def test_the_length_dispatch_selects_the_backend() -> None:
    """A short input reaches the built-in; a long one reaches OpenSSL."""
    counts = {"builtin": 0, "openssl": 0}
    real_builtin = _crypto._builtin_digest
    real_openssl = _crypto._openssl_digest

    def counting_builtin(key: bytes, message: bytes, name: str) -> bytes:
        counts["builtin"] += 1
        return real_builtin(key, message, name)

    def counting_openssl(key: bytes, message: bytes, name: str) -> bytes:
        counts["openssl"] += 1
        return real_openssl(key, message, name)

    helpers: tuple[tuple[str, Callable[[bytes, bytes], object]], ...] = (
        ("hmac_sha256_bytes", hmac_sha256_bytes),
        ("hmac_sha256_hex", hmac_sha256_hex),
        (
            "hmac_sha256_bytes_truncated",
            lambda k, m: hmac_sha256_bytes_truncated(k, m, 8),
        ),
        (
            "hmac_sha256_hex_truncated",
            lambda k, m: hmac_sha256_hex_truncated(k, m, 16),
        ),
        ("hmac_sha256_verify", lambda k, m: hmac_sha256_verify(k, m, "00")),
        (
            "hmac_sha256_verify_truncated",
            lambda k, m: hmac_sha256_verify_truncated(k, m, "00", 2),
        ),
    )
    short = b"books:4271"
    long_message = b"m" * (_BUILTIN_MAX_BYTES + 1)

    _crypto._builtin_digest = counting_builtin
    _crypto._openssl_digest = counting_openssl
    try:
        for name, helper in helpers:
            counts["builtin"] = 0
            counts["openssl"] = 0
            helper(b"a-key", short)
            check(
                f"{name}: a short message takes the backend that scales",
                counts == {"builtin": 1, "openssl": 0},
                f"{counts}",
            )
            counts["builtin"] = 0
            counts["openssl"] = 0
            helper(b"a-key", long_message)
            check(
                f"{name}: a long message takes the backend that hashes fast",
                counts == {"builtin": 0, "openssl": 1},
                f"{counts}",
            )
            counts["builtin"] = 0
            counts["openssl"] = 0
            helper(b"k" * (_BUILTIN_MAX_BYTES + 1), short)
            check(
                f"{name}: a long key takes the backend that hashes fast",
                counts == {"builtin": 0, "openssl": 1},
                f"{counts}",
            )
    finally:
        _crypto._builtin_digest = real_builtin
        _crypto._openssl_digest = real_openssl


def test_verification_accepts_and_rejects() -> None:
    """Both verify helpers accept their own signature and reject every mutation."""
    for case in cases():
        full = hmac_sha256_hex(case.key, case.message)
        check(
            f"verify accepts: {case.label}",
            hmac_sha256_verify(case.key, case.message, full),
        )
        truncated = hmac_sha256_hex_truncated(case.key, case.message, 16)
        check(
            f"verify_truncated accepts: {case.label}",
            hmac_sha256_verify_truncated(case.key, case.message, truncated, 16),
        )

    key = b"a-key"
    message = b"books:4271"
    full = hmac_sha256_hex(key, message)
    rejected = 0
    for index in range(len(full)):
        mutated = (
            full[:index] + ("0" if full[index] != "0" else "1") + full[index + 1 :]
        )
        if not hmac_sha256_verify(key, message, mutated):
            rejected += 1
    check(
        "every single-character mutation of a signature is rejected",
        rejected == len(full),
        f"{rejected} of {len(full)}",
    )
    check(
        "a truncated signature does not verify as the full one",
        not hmac_sha256_verify(key, message, full[:16]),
    )
    check(
        "an empty signature is rejected",
        not hmac_sha256_verify(key, message, ""),
    )
    check(
        "a signature of the wrong length is rejected by the truncated verify",
        not hmac_sha256_verify_truncated(key, message, full, 16),
    )


def test_verification_is_a_constant_time_comparison() -> None:
    """The verify helpers end in compare_digest, not in ``==``."""
    for helper in (hmac_sha256_verify, hmac_sha256_verify_truncated):
        source = inspect.getsource(helper)
        check(
            f"{helper.__name__} compares with compare_digest",
            "hmac.compare_digest(" in source,
            "a signature comparison that is not constant time leaks the "
            "expected value one character at a time",
        )
        check(
            f"{helper.__name__} does not compare signatures with ==",
            "== expected" not in source and "signature_hex ==" not in source,
        )


def test_the_backend_bindings_are_pinned() -> None:
    """Both backends are process-lifetime objects read from module scope."""
    check(
        "the built-in backend binding is pinned",
        is_immortal(_crypto._builtin_digest),
        "a module-level name read on every signature must not carry a "
        "contended reference count",
    )
    check(
        "the OpenSSL backend binding is pinned",
        is_immortal(_crypto._openssl_digest),
    )
    check(
        "the threshold is a positive number of bytes",
        isinstance(_BUILTIN_MAX_BYTES, int) and _BUILTIN_MAX_BYTES > 0,
        f"{_BUILTIN_MAX_BYTES}",
    )


def main() -> bool:
    print("=" * 70)
    print("Unified HMAC helpers — parity across both backends")
    print("=" * 70)
    test_every_helper_matches_the_reference()
    test_both_backends_agree()
    test_the_length_dispatch_selects_the_backend()
    test_verification_accepts_and_rejects()
    test_verification_is_a_constant_time_comparison()
    test_the_backend_bindings_are_pinned()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
