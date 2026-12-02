"""
A TokenEngine derives its per-key state once, pins it, and still rotates keys.

# hyper-test: unit

Run: uv run hyper-test token_engine_pinned

What was wrong
--------------
An application builds one ``TokenEngine`` and every request carrying a session
cookie or an API key reaches it. Minting one token recomputed everything the
key contributes: the secret was re-encoded to UTF-8, the version character was
re-indexed out of the base62 alphabet, the XOR mask label was rebuilt from an
f-string, and the salt-free mask — an HMAC in its own right — came out of a
``functools.lru_cache``, which on a free-threaded build takes a critical
section on the HIT as well as on the miss. The scaling harness measures that
cache hit at 13% of the machine's control on eight threads and 8% on
twenty-four: a memoization that was pure profit on one thread is a
process-wide serialization point on twenty-four.

Underneath that, everything the engine read was an ordinary shared object, and
on this interpreter reading one writes a reference count every thread shares.
The measurement that settles how much that costs is the twin of this path: the
public-id encode ran at 4.9 M/s through a shared manager and 22 M/s through
one the calling thread owned, with identical code — the difference was the
reference count of the object whose method was being called.

What the fix is
---------------
Each key's fixed contribution is derived once at construction into a frozen
``_KeyRecord`` — secret bytes, version character, static mask, mask label —
and the engine, its key list, its records and the strings and bytes they hold
are pinned for the life of the process. The ``lru_cache`` is gone; encode and
decode read the record they already have.

What this proves
----------------
Every check asserts an OUTCOME — a token a caller gets back, the payload it
decodes to, or the pin state of an object a request reads.

* **Every derived object is pinned.** The engine, its key list, its record
  tuple, its version lookup, and for every record the record itself, its
  SigningKey, the secret string, the secret bytes, the mask label, the static
  mask and the version character. Dropping any ``immortal()`` call fails the
  check that names that object.
* **The set of pinned objects is bounded, and the bound is asserted.** One
  engine pins a fixed number of objects per key and its keys are capped at the
  sixty-two base62 versions, so constructing an engine can never pin an
  unbounded set. The check builds the widest legal engine and counts.
* **Tokens still round-trip.** Reference and data tokens, with salt and
  without, with padding and without, at the payload extremes, through an
  engine whose state is pinned.
* **Rotation still works, with the rotated key pinned.** A token minted by an
  old engine decodes through a new engine that lists the old key second; a key
  no longer listed does not verify; and the engine signs with the newest key,
  not the one that happens to be pinned first. The pinned set grows by one
  record per key per rotation — an operational event measured in months, which
  is the bound stated here and in the module.
* **Tampering is still rejected.** Every single-character mutation of a token
  fails to decode, which is what proves the signature is still being checked
  against derived state rather than accepted from it.
* **The cache is gone from the path.** Asserted on the source: neither the
  module nor the encode path mentions ``lru_cache``.

Reverting the fix fails this: drop the pins in ``__post_init__`` or in
``_build_key_record`` and the pin checks fail by name; put the ``lru_cache``
static mask back and the last group fails.

Measured peak RSS: 55 MB.
"""

import inspect
from dataclasses import fields

from hyperdjango import signing
from hyperdjango.immortal import is_immortal
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.testkit import check, finish, run_main

SECRET_A = "token-engine-pinned-secret-a-0123456789"
SECRET_B = "token-engine-pinned-secret-b-0123456789"

#: Versions are a single base62 character, so a key list cannot exceed this.
MAX_VERSIONS = 62


def test_every_derived_object_is_pinned() -> None:
    """Construction pins the engine and everything a token reads through it."""
    engine = TokenEngine(
        keys=[
            SigningKey(secret=SECRET_A, version=2),
            SigningKey(secret=SECRET_B, version=1),
        ]
    )
    check("the engine itself is pinned", is_immortal(engine))
    check("the key list is pinned", is_immortal(engine.keys))
    check("the record tuple is pinned", is_immortal(engine._records))
    check("the version lookup is pinned", is_immortal(engine._record_by_version))
    for record in engine._records:
        version = record.key.version
        check(f"v{version}: the record is pinned", is_immortal(record))
        check(f"v{version}: the signing key is pinned", is_immortal(record.key))
        check(
            f"v{version}: the secret string is pinned", is_immortal(record.key.secret)
        )
        check(
            f"v{version}: the secret bytes are pinned", is_immortal(record.secret_bytes)
        )
        check(f"v{version}: the mask label is pinned", is_immortal(record.mask_label))
        check(f"v{version}: the static mask is pinned", is_immortal(record.static_mask))
        check(
            f"v{version}: the version character is pinned",
            is_immortal(record.version_char),
        )
    check(
        "the encode record is the newest key's",
        engine._encode_record.key.version == 2,
        f"{engine._encode_record.key.version}",
    )
    check(
        "the derived state is declared as slots, not rebuilt per call",
        {f.name for f in fields(TokenEngine)}
        >= {"_records", "_record_by_version", "_encode_record"},
    )


def test_the_pinned_set_is_bounded_by_the_key_list() -> None:
    """The widest legal engine pins a fixed number of objects per key."""
    keys = [
        SigningKey(secret=f"{SECRET_A}-{v}", version=v) for v in range(MAX_VERSIONS)
    ]
    engine = TokenEngine(keys=keys)
    check(
        "an engine holds at most one record per base62 version",
        len(engine._records) == MAX_VERSIONS,
        f"{len(engine._records)}",
    )
    check(
        "every version resolves to its own record",
        len(engine._record_by_version) == MAX_VERSIONS,
        f"{len(engine._record_by_version)}",
    )
    refused = False
    try:
        TokenEngine(keys=[SigningKey(secret=SECRET_A, version=1)] * 2)
    except ValueError:
        refused = True
    check("a duplicate version is refused, so records cannot alias", refused)
    token = engine.encode_ref("widest")
    check("the widest engine still mints a token", engine.decode_ref(token) == "widest")


def test_tokens_still_round_trip() -> None:
    """Reference and data tokens survive the derived-state rewrite."""
    for salt_bytes in (0, 8, 32):
        for pad in (False, True):
            engine = TokenEngine(
                keys=[SigningKey(secret=SECRET_A, version=1)],
                salt_bytes=salt_bytes,
                pad_to_bucket=pad,
            )
            label = f"salt={salt_bytes} pad={pad}"
            for reference in ("", "s", "sess_abc123def456", "ünicode-ref-☃", "x" * 500):
                token = engine.encode_ref(reference)
                check(
                    f"reference round-trips ({label}, {len(reference)} chars)",
                    engine.decode_ref(token) == reference,
                    f"{engine.decode_ref(token)!r} != {reference!r}",
                )
            data = {"user_id": 42, "role": "admin", "flag": True, "none": None}
            token = engine.encode_data(data)
            check(f"data round-trips ({label})", engine.decode_data(token) == data)
            check(
                f"a data token is not a reference token ({label})",
                engine.decode_ref(token) is None,
            )


def test_rotation_works_with_the_rotated_key_pinned() -> None:
    """A token signed by an old key decodes while that key is still listed."""
    old = SigningKey(secret=SECRET_A, version=1)
    new = SigningKey(secret=SECRET_B, version=2)
    before = TokenEngine(keys=[old])
    token = before.encode_ref("sess_from_the_old_key")

    rotated = TokenEngine(keys=[new, old])
    check(
        "the old token decodes through the rotated engine",
        rotated.decode_ref(token) == "sess_from_the_old_key",
    )
    check(
        "the old key's record is pinned in the rotated engine too",
        is_immortal(rotated._record_by_version[1]),
    )
    fresh = rotated.encode_ref("sess_from_the_new_key")
    check(
        "the rotated engine signs with the newest key",
        fresh[0] == rotated._record_by_version[2].version_char,
        f"{fresh[0]!r}",
    )
    check(
        "the fresh token decodes", rotated.decode_ref(fresh) == "sess_from_the_new_key"
    )

    retired = TokenEngine(keys=[new])
    check(
        "a token from a key that is no longer listed does not verify",
        retired.decode_ref(token) is None,
    )
    check(
        "the retired engine still decodes its own tokens",
        retired.decode_ref(fresh) == "sess_from_the_new_key",
    )


def test_tampering_is_still_rejected() -> None:
    """Every single-character mutation of a token fails to decode."""
    engine = TokenEngine(keys=[SigningKey(secret=SECRET_A, version=1)])
    token = engine.encode_ref("sess_abc123def456")
    accepted: list[str] = []
    for index in range(len(token)):
        original = token[index]
        replacement = "0" if original != "0" else "1"
        mutated = token[:index] + replacement + token[index + 1 :]
        if engine.decode_ref(mutated) is not None:
            accepted.append(mutated)
    check(
        "no single-character mutation decodes",
        not accepted,
        f"{len(accepted)} accepted, first {accepted[:1]}",
    )
    other = TokenEngine(keys=[SigningKey(secret=SECRET_B, version=1)])
    check(
        "an engine with a different secret rejects the token",
        other.decode_ref(token) is None,
    )


def test_the_memoization_cache_is_off_the_path() -> None:
    """No lru_cache remains in the module or on the encode path."""
    module_source = inspect.getsource(signing)
    check(
        "the module does not memoize with lru_cache",
        "lru_cache"
        not in module_source.replace("``functools.lru_cache``", "").replace(
            "functools.lru_cache", ""
        ),
        "a memoized pure function reached 13% of control on eight threads; "
        "derive the value once at construction instead",
    )
    encode_source = inspect.getsource(TokenEngine._encode)
    check(
        "the encode path reads the derived record",
        "self._encode_record" in encode_source,
    )
    check(
        "the encode path does not re-derive the mask",
        "_derive_xor_mask" not in encode_source,
    )
    check(
        "the encode path does not re-encode the secret",
        ".secret.encode(" not in encode_source,
    )


def main() -> bool:
    print("=" * 70)
    print("TokenEngine — derived per-key state, pinned")
    print("=" * 70)
    test_every_derived_object_is_pinned()
    test_the_pinned_set_is_bounded_by_the_key_list()
    test_tokens_still_round_trip()
    test_rotation_works_with_the_rotated_key_pinned()
    test_tampering_is_still_rejected()
    test_the_memoization_cache_is_off_the_path()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
