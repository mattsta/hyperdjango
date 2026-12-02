"""
A token's payload converts to base62 as bytes, with no Python integer.

# hyper-test: unit

Run: uv run hyper-test token_payload_encoding

What was wrong
--------------
``_bytes_to_base62`` read its argument into a Python integer before it encoded
anything::

    value = int.from_bytes(b"\\x01" + data, "big")
    return _BASE62.encode(value)

and ``_base62_to_bytes`` did the mirror of it, decoding to an integer and then
asking that integer for its bit length and its bytes. A signed token pays both
twice — once for the obfuscated payload and once for the truncated HMAC — so
every session cookie and every API key the platform mints or verifies ran
through four of them.

``int.from_bytes`` is a CLASSMETHOD, reached by name on the ``int`` type. Every
call walks the type's dictionary and allocates a bound method that holds the
type, and on a free-threaded build that shared touch is the whole cost: the
scaling harness measures the two lines above at 7.48 million a second on one
thread and 3.84 million on twenty-four — it goes BACKWARDS with width, at eight
per cent of what the same machine does with nothing shared.

The integer was never wanted. The converter is native and it immediately took
the bignum apart again into the bytes it had been handed in the first place.

What the fix is
---------------
Two native entry points that take and give bytes — ``base_encode_bytes`` and
``base_decode_bytes`` — running the same limb arithmetic the integer path ran.
A value is big-endian, leading zero bytes carry no magnitude, and a decode
answers in minimal form, which is exactly the reading ``int.from_bytes(data,
"big")`` and ``int.to_bytes`` gave. ``_bytes_to_base62`` and
``_base62_to_bytes`` call them directly; so do ``BaseEncoder.encode_bytes``,
``decode_to_bytes``, ``encode_random`` and the random public-id strategy.

What this proves
----------------
Every check asserts an OUTCOME — the string a caller gets, the bytes that come
back, or the refusal a hostile input earns.

* **The roundtrip is exact over hostile shapes**: empty, one byte, a lone zero
  byte, runs of leading zeros, every single byte value, the 33-byte blob a
  salted token produces, and 3 KiB — near the widest single value the digit
  ceiling admits. Leading zeros are what the 0x01 sentinel exists for and are
  what a magnitude-only encoding loses.
* **It agrees with the integer path it replaced.** For every one of those
  inputs the native encode equals ``base_encode(int.from_bytes(data, "big"))``
  and the native decode equals ``int.to_bytes`` at the length the value's bit
  count implies. That is the parity the old callers can be judged by.
* **Tokens still round-trip and tampering is still refused**, through the real
  engine, with salt and without, since the conversion is what carries the
  signature.
* **Non-canonical and malformed codes are still refused**: a leading zero
  digit, a byte outside the alphabet, the empty string, a code past the digit
  ceiling, and a code whose value carries no sentinel byte.
* **The hot path does not reach ``int.from_bytes``.** Asserted on the source of
  both converters and of ``BaseEncoder.encode_bytes``: a classmethod looked up
  by name on a type is the defect, and it comes back invisibly.

Reverting the fix fails this: put ``int.from_bytes`` back in
``_bytes_to_base62`` and the source check names it; hand
``base_encode_bytes`` a magnitude reading that drops the sentinel and the
leading-zero roundtrips fail.

Measured peak RSS: 58 MB.
"""

import inspect

from hyperdjango.immortal import is_immortal
from hyperdjango.native import base_decode_bytes, base_encode, base_encode_bytes
from hyperdjango.public_id import ALPHANUMERIC_CHARS, BaseEncoder
from hyperdjango.signing import (
    _BASE62_ALPHABET,
    SigningKey,
    TokenEngine,
    _base62_to_bytes,
    _bytes_to_base62,
)
from hyperdjango.testkit import check, finish, run_main

SECRET = "token-payload-encoding-secret-0123456789abcdef"

#: The shapes a token's converter actually meets, plus the ones that break a
#: magnitude-only encoding. The widest here is 3 KiB: base62 spends about 1.34
#: digits per byte and the converter's digit ceiling is 4300, so 3 KiB is close
#: to the widest single value either direction will convert at all.
HOSTILE: tuple[bytes, ...] = (
    b"",
    b"\x00",
    b"\x01",
    b"\xff",
    b"\x00\x00\x00",
    b"\x00\x00\x00\x01",
    b"\x00" * 32,
    bytes(range(33)),
    bytes([0, 0, *range(1, 32)]),
    bytes(range(256)),
    b"\xff" * 33,
    bytes(3072),
    bytes((i * 7 + 3) % 256 for i in range(3072)),
)


def test_the_roundtrip_is_exact() -> None:
    """Every shape comes back byte for byte, leading zeros included."""
    for data in HOSTILE:
        code = _bytes_to_base62(data)
        check(
            f"a {len(data)}-byte payload encodes to a non-empty code",
            bool(code),
            f"{data[:8]!r}…",
        )
        back = _base62_to_bytes(code)
        check(
            f"a {len(data)}-byte payload roundtrips exactly",
            back == data,
            f"got {len(back)} bytes, wanted {len(data)}",
        )


def test_leading_zeros_survive() -> None:
    """Two payloads that differ only in leading zeros encode differently.

    This is the property the sentinel exists for: as a magnitude they are the
    same number, and an encoder that forgot the sentinel would hand both the
    same token, which is two references sharing one signed string.
    """
    a = b"\x00\x00hello"
    b = b"hello"
    check(
        "payloads differing only in leading zeros encode apart",
        _bytes_to_base62(a) != _bytes_to_base62(b),
    )
    check(
        "the padded one decodes back to itself",
        _base62_to_bytes(_bytes_to_base62(a)) == a,
    )
    check(
        "the bare one decodes back to itself",
        _base62_to_bytes(_bytes_to_base62(b)) == b,
    )


def test_it_agrees_with_the_integer_path() -> None:
    """The bytes converter answers what the integer converter answered."""
    for data in HOSTILE:
        sentinel = b"\x01" + data
        want = base_encode(int.from_bytes(sentinel, "big"), ALPHANUMERIC_CHARS)
        got = base_encode_bytes(sentinel, ALPHANUMERIC_CHARS)
        check(
            f"encode of {len(data)} bytes matches the integer path",
            got == want,
            f"{got[:24]} != {want[:24]}",
        )
        value = int.from_bytes(sentinel, "big")
        want_bytes = value.to_bytes((value.bit_length() + 7) // 8, "big")
        check(
            f"decode of {len(data)} bytes matches the integer path",
            base_decode_bytes(want, ALPHANUMERIC_CHARS) == want_bytes,
        )


def test_zero_and_empty_are_the_zero_digit() -> None:
    """A magnitude of nothing is the alphabet's zero digit, both readings."""
    for data in (b"", b"\x00", b"\x00" * 16):
        check(
            f"{len(data)} zero bytes encode to the zero digit",
            base_encode_bytes(data, ALPHANUMERIC_CHARS) == ALPHANUMERIC_CHARS[0],
        )
    check(
        "the zero digit decodes to no bytes at all",
        base_decode_bytes(ALPHANUMERIC_CHARS[0], ALPHANUMERIC_CHARS) == b"",
    )


def test_malformed_codes_are_refused() -> None:
    """The refusals the token path depends on all still fire."""
    code = _bytes_to_base62(b"session-reference")
    for bad, why in (
        ("0" + code, "a leading zero digit is non-canonical"),
        ("", "the empty string is not a code"),
        (code + "!", "a byte outside the alphabet"),
        ("0", "the zero digit carries no sentinel byte"),
    ):
        raised = False
        try:
            _base62_to_bytes(bad)
        except ValueError:
            raised = True
        check(f"refused: {why}", raised, f"{bad[:16]!r} was accepted")

    raised = False
    try:
        base_decode_bytes("1" * 5000, ALPHANUMERIC_CHARS)
    except ValueError:
        raised = True
    check("refused: a code past the digit ceiling", raised)

    raised = False
    try:
        base_encode_bytes(b"\x01", "x")
    except ValueError:
        raised = True
    check("refused: an alphabet with fewer than two digits", raised)


def test_the_encoder_object_agrees() -> None:
    """``BaseEncoder``'s byte methods answer what its integer ones answer."""
    encoder = BaseEncoder(ALPHANUMERIC_CHARS)
    for data in HOSTILE[:10]:
        check(
            f"encode_bytes of {len(data)} bytes matches encode(int)",
            encoder.encode_bytes(data)
            == encoder.encode(int.from_bytes(data, "big") if data else 0),
        )
    payload = b"\x00\x00\x2a\xff"
    code = encoder.encode_bytes(payload)
    check(
        "decode_to_bytes pads back to the width asked for",
        encoder.decode_to_bytes(code, 4) == payload,
    )
    check(
        "decode_to_bytes pads a short value on the left",
        encoder.decode_to_bytes(code, 8) == b"\x00" * 4 + payload,
    )
    overflowed = False
    try:
        encoder.decode_to_bytes(code, 1)
    except OverflowError:
        overflowed = True
    check("decode_to_bytes refuses a width the value does not fit", overflowed)
    check(
        "encode_bytes_padded reaches the width asked for",
        len(encoder.encode_bytes_padded(b"\x05", 12)) == 12,
    )


def test_tokens_still_round_trip() -> None:
    """The real engine, which is what the converters are on the path of."""
    for salt_bytes, pad in ((8, False), (0, False), (8, True), (32, True)):
        engine = TokenEngine(
            keys=[SigningKey(secret=SECRET, version=1)],
            salt_bytes=salt_bytes,
            pad_to_bucket=pad,
        )
        for reference in ("", "s", "8f14e45fceea167a5a36dedd4bea2543", "x" * 2000):
            token = engine.encode_ref(reference)
            check(
                f"salt={salt_bytes} pad={pad}: a {len(reference)}-char reference roundtrips",
                engine.decode_ref(token) == reference,
            )
        data = {"user_id": 42, "role": "admin", "n": -1, "f": 1.5, "b": True}
        token = engine.encode_data(data)
        check(
            f"salt={salt_bytes} pad={pad}: a data token roundtrips",
            engine.decode_data(token) == data,
        )


def test_tampering_is_still_rejected() -> None:
    """A mutated token decodes to nothing, at every position."""
    engine = TokenEngine(keys=[SigningKey(secret=SECRET, version=1)])
    token = engine.encode_ref("sess_abc123")
    accepted: list[str] = []
    for i in range(len(token)):
        original = token[i]
        replacement = "0" if original != "0" else "1"
        mutated = token[:i] + replacement + token[i + 1 :]
        if engine.decode_ref(mutated) is not None:
            accepted.append(mutated)
    check(
        "no single-character mutation of a token decodes",
        not accepted,
        f"{accepted[:2]}",
    )


def test_what_the_converters_read_is_pinned() -> None:
    """Both converters take the alphabet as an argument, twice per token.

    It is a module-level string that lives for the process, and an ordinary
    one carries a reference count every thread writes on every load.
    """
    check("the alphabet the token format uses is pinned", is_immortal(_BASE62_ALPHABET))
    check("the native encode binding is pinned", is_immortal(base_encode_bytes))
    check("the native decode binding is pinned", is_immortal(base_decode_bytes))


def test_the_hot_path_has_no_classmethod_lookup() -> None:
    """``int.from_bytes`` is what this row was about; it must stay gone."""
    for name, source in (
        ("_bytes_to_base62", inspect.getsource(_bytes_to_base62)),
        ("_base62_to_bytes", inspect.getsource(_base62_to_bytes)),
        ("BaseEncoder.encode_bytes", inspect.getsource(BaseEncoder.encode_bytes)),
        ("BaseEncoder.encode_random", inspect.getsource(BaseEncoder.encode_random)),
        ("BaseEncoder.decode_to_bytes", inspect.getsource(BaseEncoder.decode_to_bytes)),
    ):
        body = "\n".join(
            line
            for line in source.splitlines()
            if not line.lstrip().startswith(("#", '"', "'"))
        )
        check(f"{name} does not call int.from_bytes", "int.from_bytes(" not in body)
        check(f"{name} does not call .to_bytes", ".to_bytes(" not in body)


def main() -> bool:
    print("=" * 70)
    print("Token payload encoding — bytes to base62, with no integer between")
    print("=" * 70)
    test_the_roundtrip_is_exact()
    test_leading_zeros_survive()
    test_it_agrees_with_the_integer_path()
    test_zero_and_empty_are_the_zero_digit()
    test_malformed_codes_are_refused()
    test_the_encoder_object_agrees()
    test_what_the_converters_read_is_pinned()
    test_tokens_still_round_trip()
    test_tampering_is_still_rejected()
    test_the_hot_path_has_no_classmethod_lookup()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
