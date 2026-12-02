"""
Signers hold pinned key bytes; the unit draw and the URL-safe mint are native.

# hyper-test: unit

Run: uv run hyper-test crypto_followups

What was wrong
--------------
Four signing paths still encoded a shared secret string on every call. REST
cursor signing and verification (``sign_server_cursor_id``,
``verify_server_cursor_id``, ``encode_cursor``, ``decode_cursor``) cached the
resolved secret as a ``str`` and called ``.encode()`` on it per cursor — and
the ephemeral ``token_hex(32)`` fallback was never pinned at all.
``SessionAuth`` computed and verified the session auth hash through
``get_session_auth_hash(password_hash, self.secret)``, encoding the secret per
hash-verified request. ``PasswordResetTokenGenerator`` encoded its secret per
token. Each call took a reference on one ordinary object every signing thread
shares — on free-threaded 3.14t an atomic write to a count every such thread
writes (``scripts/bench_hmac_thread_scaling.py``: 58 % of control for the
per-call ``.encode()`` shape, 111 % over pinned bytes).

Two entropy shapes reached shared objects per call. ``random_unit`` — the draw
``StampedeProtection.get`` makes on every cache hit — built its float through
``int.from_bytes``, a classmethod looked up by name on the int type per draw,
and the hit also loaded ``time.time`` and ``math.log`` through their modules.
``token_urlsafe`` — every CSRF token, session id and signed-token reference —
encoded through ``base64.urlsafe_b64encode``, which reads the standard
library's module-level ``_urlsafe_encode_translation`` table per call.

What this proves
----------------
* Every signature keeps its wire format: a cursor id, a keyset cursor, a
  session auth hash, a password-reset token and the cache-bust token each carry
  exactly the digest the stdlib ``hmac`` gives over ``secret.encode()`` (the old
  computation, written out here as the oracle), and a value built the old way
  is still accepted — so nothing issued before the change stops verifying.
* The cursor key (configured and ephemeral), ``SessionAuth``'s hash key and the
  reset generator's key are pinned bytes equal to the encoded secret.
* ``random_unit`` is the pinned native, returns floats in ``[0, 1)`` on the
  ``2**-53`` grid with the low bit random, passes a 64-bin chi-square at a
  fixed sample size against a fixed threshold, and threads draw disjoint values.
* ``token_urlsafe`` is the pinned native and gives, for every length 0..96 and
  at the 4096-byte ceiling, the unpadded URL-safe string the old composition
  gives over the same bytes (checked by decoding it and re-encoding the old
  way); it refuses a negative count and one past the ceiling.
* A CSRF token keeps its ``<43 url-safe chars>.<16 hex>`` shape, validates, and
  a token minted the old way validates under the new middleware.
* The stampede hit's pinned clock and log still serve a warm entry and refuse
  an expired one.

Memory: the largest input is one 4096-byte draw. Measured peak RSS: 150 MB.
"""

import asyncio
import base64
import hmac
import math
import os
import threading
import time
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import random_unit_native, token_urlsafe_native

from hyperdjango import cache_adapters, keyset, rest
from hyperdjango.auth.password_reset import PasswordResetTokenGenerator
from hyperdjango.auth.sessions import (
    SessionAuth,
    get_session_auth_hash,
    session_auth_hash_with_key,
    verify_session_auth_hash,
    verify_session_auth_hash_with_key,
)
from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import StampedeProtection
from hyperdjango.clock import unix_time
from hyperdjango.immortal import is_immortal
from hyperdjango.native import _crypto
from hyperdjango.native._crypto import random_unit, token_urlsafe
from hyperdjango.standalone_middleware import CSRFMiddleware
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.versioning import _make_cache_bust_token

SECRET_TEXT = "crypto-followups-test-secret-0123456789abcdef"
#: The ceiling the native draw refuses past.
MAX_RANDOM_BYTES = 4096
#: Chi-square sample: 64 bins of 1000 expected draws each.
CHI_BINS = 64
CHI_DRAWS = 64_000
#: The 64-bin statistic has 63 degrees of freedom (mean 63, sd ~11.2); a true
#: uniform exceeds 120 with probability around 1e-6, so this threshold fails
#: only a biased generator, deterministically enough for a gate.
CHI_THRESHOLD = 120.0
THREADS = 8
DRAWS_PER_THREAD = 2_000
URLSAFE_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)
HEX_ALPHABET = frozenset("0123456789abcdef")


def runtime_str(text: str) -> str:
    """A string equal to ``text`` built at run time, so it is not the interned
    (and therefore already immortal) literal."""
    return "".join([text[:1], text[1:]])


def oracle_hex(secret: str, message: str) -> str:
    """The digest every changed site computed before: stdlib HMAC-SHA256 over
    the per-call encoding of the secret string."""
    return hmac.new(secret.encode(), message.encode(), "sha256").hexdigest()


def old_urlsafe(raw: bytes) -> str:
    """The composition ``token_urlsafe`` used before it was native."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def urlsafe_bytes(text: str) -> bytes:
    """Decode an unpadded URL-safe string back to its bytes."""
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass(slots=True)
class ResetUser:
    id: int | None
    password_hash: str
    last_login: str | None


# ── REST cursors ────────────────────────────────────────────────────────────


def test_cursor_key_and_wire_format() -> None:
    secret = runtime_str(SECRET_TEXT)
    keyset.reset_cursor_signing_key()
    with override_setting("CURSOR_SECRET", secret):
        key = keyset.cursor_signing_key()
        check("the cursor key is the encoded secret", key == secret.encode())
        check("the cursor key is pinned", is_immortal(key))
        check(
            "a second resolution returns the cached key",
            keyset.cursor_signing_key() is key,
        )

        payload = "42:0f8e1c2a-7d3b-4f6e-9a01-5c2b8d7e6f40:1727200000.25"
        signed = rest.sign_server_cursor_id(payload)
        check(
            "a server cursor id carries the old signature",
            signed == f"{payload}:{oracle_hex(secret, payload)[:32]}",
            signed,
        )
        old_signature = oracle_hex(secret, payload)[:32]
        check(
            "a server cursor id signed the old way verifies",
            rest.verify_server_cursor_id(payload, old_signature),
        )
        check(
            "a server cursor id under another secret is refused",
            not rest.verify_server_cursor_id(
                payload, oracle_hex("another-secret-0123456789abcdef", payload)[:32]
            ),
        )

        values = (17, "zebra:stripes", 3.5)
        cursor = keyset.encode_cursor("next", values)
        inner = base64.urlsafe_b64decode(cursor).decode()
        cursor_payload, signature = inner.rsplit(":", 1)
        check(
            "a keyset cursor carries the old signature",
            signature == oracle_hex(secret, cursor_payload)[:32],
            inner,
        )
        rebuilt = base64.urlsafe_b64encode(
            f"{cursor_payload}:{oracle_hex(secret, cursor_payload)[:32]}".encode()
        ).decode()
        decoded = keyset.decode_cursor(rebuilt)
        check(
            "a keyset cursor signed the old way decodes to its values",
            decoded is not None
            and decoded.direction == "next"
            and decoded.values == values,
            f"{decoded!r}",
        )
        forged = base64.urlsafe_b64encode(
            f"{cursor_payload}:{'0' * 32}".encode()
        ).decode()
        refusal = None
        try:
            keyset.decode_cursor(forged)
        except keyset.CursorRefused as exc:
            refusal = exc.reason
        check(
            "a keyset cursor with a forged signature is refused",
            refusal is keyset.CursorRefusal.SIGNATURE,
            f"{refusal!r}",
        )
    keyset.reset_cursor_signing_key()


def test_ephemeral_cursor_key_is_pinned() -> None:
    keyset.reset_cursor_signing_key()
    with (
        override_setting("CURSOR_SECRET", ""),
        override_setting("SECRET_KEY", "too-short"),
    ):
        key = keyset.cursor_signing_key()
        check(
            "the ephemeral cursor key is 64 hex characters of bytes",
            len(key) == 64 and frozenset(key.decode()) <= HEX_ALPHABET,
            f"{key!r}",
        )
        check("the ephemeral cursor key is pinned", is_immortal(key))
        payload = "anon:1.2.3.4:deadbeef:1.0"
        signed = rest.sign_server_cursor_id(payload)
        check(
            "the ephemeral key signs with the old digest over its hex text",
            signed == f"{payload}:{oracle_hex(key.decode(), payload)[:32]}",
        )
    keyset.reset_cursor_signing_key()


# ── Session auth hash ───────────────────────────────────────────────────────


def test_session_auth_hash_key_and_wire_format() -> None:
    secret = runtime_str(SECRET_TEXT)
    check("the test secret is not already pinned", not is_immortal(secret))
    password_hash = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"

    def get_user(user_id: int) -> dict[str, str]:
        return {"password_hash": password_hash}

    auth = SessionAuth(secret=secret, get_user=get_user)
    check(
        "SessionAuth's hash key is the encoded secret",
        auth._auth_hash_key == secret.encode(),
    )
    check("SessionAuth's hash key is pinned", is_immortal(auth._auth_hash_key))

    expected = oracle_hex(secret, password_hash)
    injected = auth._inject_session_hash({"id": 7, "password_hash": password_hash})
    check(
        "an injected session hash is the old digest",
        injected["_session_auth_hash"] == expected,
        f"{injected!r}",
    )
    check(
        "the raw password hash is not kept in the session",
        "password_hash" not in injected,
    )
    check(
        "the public str API gives the old digest",
        get_session_auth_hash(password_hash, secret) == expected,
    )
    check(
        "the key variant gives the old digest",
        session_auth_hash_with_key(password_hash, auth._auth_hash_key) == expected,
    )
    check(
        "the public verifier accepts the old digest",
        verify_session_auth_hash(expected, password_hash, secret),
    )
    check(
        "the key verifier refuses a changed password",
        not verify_session_auth_hash_with_key(
            expected, "$argon2id$changed", auth._auth_hash_key
        ),
    )
    stored = {"id": 7, "_session_auth_hash": expected}
    check(
        "a session hashed the old way verifies through SessionAuth",
        asyncio.run(auth._verify_session_hash(stored)),
    )
    stale = {"id": 7, "_session_auth_hash": oracle_hex(secret, "$argon2id$old")}
    check(
        "a session hashed over an older password is refused",
        not asyncio.run(auth._verify_session_hash(stale)),
    )


# ── Password reset and cache-bust tokens ────────────────────────────────────


def test_password_reset_key_and_wire_format() -> None:
    secret = runtime_str(SECRET_TEXT)
    generator = PasswordResetTokenGenerator(secret_key=secret, timeout=3600)
    check(
        "the reset generator's key is the encoded secret",
        generator._signing_key == secret.encode(),
    )
    check("the reset generator's key is pinned", is_immortal(generator._signing_key))
    user = ResetUser(id=11, password_hash="$argon2id$reset", last_login="2026-09-24")
    stamp = int(time.time())
    token = generator._make_token_with_timestamp(user, stamp)
    expected = oracle_hex(secret, f"11:$argon2id$reset:2026-09-24:{stamp}")
    check(
        "a reset token carries the old digest",
        token == f"{stamp}-{expected}",
        token,
    )
    check(
        "a reset token minted the old way is accepted",
        generator.check_token(user, f"{stamp}-{expected}"),
    )
    moved = ResetUser(id=11, password_hash="$argon2id$moved", last_login="2026-09-24")
    check(
        "a reset token is refused after the password changes",
        not generator.check_token(moved, token),
    )


def test_cache_bust_token_wire_format() -> None:
    secret = runtime_str(SECRET_TEXT)
    with override_setting("SECRET_KEY", secret):
        token = _make_cache_bust_token()
    check(
        "the cache-bust token is the old digest",
        token == hmac.new(secret.encode(), b"cache-bust", "sha256").hexdigest()[:32],
        token,
    )


# ── The unit draw ───────────────────────────────────────────────────────────


def test_random_unit_is_the_pinned_native() -> None:
    check("random_unit is the native draw", random_unit is random_unit_native)
    check("random_unit is pinned", is_immortal(random_unit))
    check(
        "the module's own name is the same object",
        _crypto.random_unit is random_unit_native,
    )


def test_random_unit_range_grid_and_uniformity() -> None:
    bins = [0] * CHI_BINS
    off_grid = 0
    out_of_range = 0
    odd = 0
    for _ in range(CHI_DRAWS):
        draw = random_unit()
        if not (0.0 <= draw < 1.0):
            out_of_range += 1
            continue
        scaled = draw * 2.0**53
        if scaled != math.floor(scaled):
            off_grid += 1
        elif int(scaled) & 1:
            odd += 1
        bins[int(draw * CHI_BINS)] += 1
    check("every draw is a float in [0, 1)", out_of_range == 0, f"{out_of_range}")
    check("every draw is on the 2**-53 grid", off_grid == 0, f"{off_grid}")
    # The lowest grid bit is a fair coin: 32000 expected, sd ~126, six sd.
    check(
        "the lowest of the 53 bits is random",
        abs(odd - CHI_DRAWS // 2) < 760,
        f"{odd} odd of {CHI_DRAWS}",
    )
    expected = CHI_DRAWS / CHI_BINS
    statistic = sum((count - expected) ** 2 / expected for count in bins)
    check(
        f"a {CHI_BINS}-bin chi-square over {CHI_DRAWS} draws stays under {CHI_THRESHOLD}",
        statistic < CHI_THRESHOLD,
        f"chi2={statistic:.1f}",
    )


def test_random_unit_threads_draw_their_own() -> None:
    drawn: list[list[float]] = [[] for _ in range(THREADS)]
    barrier = threading.Barrier(THREADS)

    def worker(index: int) -> None:
        barrier.wait()
        own = drawn[index]
        for _ in range(DRAWS_PER_THREAD):
            own.append(random_unit())

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(THREADS)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    every = [value for own in drawn for value in own]
    check(
        f"{THREADS} threads drew {THREADS * DRAWS_PER_THREAD} values",
        len(every) == THREADS * DRAWS_PER_THREAD,
    )
    # Two independently seeded generators collide on a 53-bit value with
    # probability ~n**2 / 2**54 — about 1.4e-8 here. A shared or replayed
    # stream would repeat whole runs.
    check(
        "no value is drawn twice across threads",
        len(set(every)) == len(every),
        f"{len(every) - len(set(every))} repeats",
    )
    firsts = {own[0] for own in drawn}
    check("every thread's first draw differs", len(firsts) == THREADS)


# ── The URL-safe mint and the CSRF token ────────────────────────────────────


def test_token_urlsafe_matches_the_old_composition() -> None:
    check("token_urlsafe is the native mint", token_urlsafe is token_urlsafe_native)
    check("token_urlsafe is pinned", is_immortal(token_urlsafe))
    mismatches: list[str] = []
    for nbytes in (*range(97), MAX_RANDOM_BYTES):
        text = token_urlsafe(nbytes)
        raw = urlsafe_bytes(text)
        if (
            len(raw) != nbytes
            or old_urlsafe(raw) != text
            or len(text) != (nbytes * 4 + 2) // 3
            or not frozenset(text) <= URLSAFE_ALPHABET
        ):
            mismatches.append(f"n={nbytes}: {text[:24]!r}")
    check(
        "every length 0..96 and the ceiling mint the old unpadded url-safe form",
        not mismatches,
        ", ".join(mismatches[:5]),
    )
    check("32 bytes mint 43 characters", len(token_urlsafe(32)) == 43)
    check(
        "two mints differ",
        token_urlsafe(32) != token_urlsafe(32),
    )
    for label, count in (
        ("a negative count", -1),
        ("one past the ceiling", MAX_RANDOM_BYTES + 1),
    ):
        try:
            token_urlsafe(count)
        except ValueError:
            refused = True
        else:
            refused = False
        check(f"token_urlsafe refuses {label}", refused)


def test_csrf_token_format_and_old_tokens() -> None:
    secret = runtime_str(SECRET_TEXT)
    middleware = CSRFMiddleware(secret=secret)
    token = middleware._generate_token()
    data, signature = token.rsplit(".", 1)
    check(
        "a CSRF token is 43 url-safe characters, a dot, 16 hex",
        len(data) == 43
        and frozenset(data) <= URLSAFE_ALPHABET
        and len(signature) == 16
        and frozenset(signature) <= HEX_ALPHABET,
        token,
    )
    check(
        "the token's data is 32 bytes in the old encoding",
        len(urlsafe_bytes(data)) == 32 and old_urlsafe(urlsafe_bytes(data)) == data,
    )
    check(
        "the token's signature is the old digest",
        signature == oracle_hex(secret, data)[:16],
    )
    check("the middleware accepts its own token", middleware._validate_token(token))
    old_data = old_urlsafe(os.urandom(32))
    old_token = f"{old_data}.{oracle_hex(secret, old_data)[:16]}"
    check(
        "a token minted the old way validates",
        middleware._validate_token(old_token),
    )


# ── The stampede hit ────────────────────────────────────────────────────────


def test_stampede_hit_reads_pinned_clock_and_log() -> None:
    check(
        "the stampede clock is the platform's unix_time (a moved test clock "
        "moves it), pinned",
        cache_adapters._now is unix_time and is_immortal(cache_adapters._now),
    )
    check(
        "the stampede log is math.log, pinned",
        cache_adapters._log is math.log and is_immortal(cache_adapters._log),
    )
    cache = StampedeProtection(backend=LocMemCache(), beta=1.0)
    cache.set("warm", {"answer": 42}, ttl=3600, compute_time_ms=50.0)
    served = sum(1 for _ in range(2_000) if cache.get("warm") == {"answer": 42})
    # An early recompute needs -0.05 * ln(u) >= ~3600: ln(u) <= -72000, which
    # no double in (0, 1) reaches.
    check("a warm entry is served on every hit", served == 2_000, f"{served}")
    cache.set("gone", {"answer": 0}, ttl=-1, compute_time_ms=50.0)
    check("an expired entry is not served", cache.get("gone") is None)


def main() -> bool:
    print("=" * 70)
    print("Crypto follow-ups — pinned signer keys, native unit draw and url-safe mint")
    print("=" * 70)
    test_cursor_key_and_wire_format()
    test_ephemeral_cursor_key_is_pinned()
    test_session_auth_hash_key_and_wire_format()
    test_password_reset_key_and_wire_format()
    test_cache_bust_token_wire_format()
    test_random_unit_is_the_pinned_native()
    test_random_unit_range_grid_and_uniformity()
    test_random_unit_threads_draw_their_own()
    test_token_urlsafe_matches_the_old_composition()
    test_csrf_token_format_and_old_tokens()
    test_stampede_hit_reads_pinned_clock_and_log()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
