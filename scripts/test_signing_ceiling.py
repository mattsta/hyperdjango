"""
A token payload too large for the format is refused by the format, not by base62.

# hyper-test: unit

Run: uv run hyper-test signing_ceiling

What was wrong
--------------
``TokenEngine.encode_data`` admitted a 4096-byte payload and the base62
converter underneath it refused one long before that. The converter writes at
most ``BASE_MAX_DIGITS`` base-62 digits and raises past it; 4300 digits is a
value under ``62**4300``, which is a byte string of at most 3200 bytes. A data
token adds to whatever the caller hands in — zlib's expansion of incompressible
bytes, a two-byte length prefix and a random tail when padding is on, the salt,
and the 0x01 sentinel that makes the byte round trip exact — so a 4 KB payload
of bytes that do not compress arrived at the converter around 4360 bytes wide
and came back with ``base_encode_bytes: value needs more than 4300 digits in
this alphabet``.

Two ceilings, and the wrong one was reached first. A caller who handed a dict
to a token engine got an error about digits in an alphabet, from a layer they
never called, naming a limit that appears nowhere in the token API — while the
module's own "payload too large" message, which says the thing that is
actually true and how far over they are, was unreachable for exactly the
payloads that needed it. ``encode_ref`` had no ceiling of its own at all, so a
long reference string reached the converter the same way.

What the fix is
---------------
One ceiling, and it is the converter's. The extension publishes
``BASE_MAX_DIGITS`` — the constant its own refusal is written against — and
the module restates it in the unit a caller meets it in. A byte string of N
bytes is a value below ``2**(8N)``, so every N-byte string is writable exactly
when ``2**(8N) <= 62**BASE_MAX_DIGITS``; the largest such N is
``_MAX_BASE62_BYTES``, computed exactly, once, at import. Everything the token
format appends is then subtracted from it: the 0x01 sentinel costs the value
one bit rather than one byte, which is what ``_MAX_OBFUSCATED_BYTES`` states,
and each engine subtracts its own salt and its own
padding rounding in ``__post_init__`` to get ``_max_payload_bytes``, then
zlib's documented worst case to get ``_max_data_bytes``. ``_encode`` refuses a
payload past the first, before doing any work on it; ``encode_data`` refuses
raw JSON past the second. Both messages name the number and the engine
settings it came from.

What this proves
----------------
* **The module refuses first, with its own message, on both paths.** A data
  payload one byte over and a reference one byte over each raise a
  ``ValueError`` naming the module's bound — and the message never mentions
  ``base_encode``.
* **One byte under still works.** A payload of exactly the bound encodes and
  decodes back to the value that went in, for every combination of salt and
  padding the engine accepts.
* **The bound is the converter's, not a guess at it.** The widest byte string
  the module will hand over encodes in at most ``BASE_MAX_DIGITS`` digits, and
  one byte more is refused by the converter — so the module's ceiling sits
  exactly at the converter's, with nothing admitted past it and nothing usable
  given up short of it. The same on the integer path: the largest value
  writable in ``BASE_MAX_DIGITS`` digits encodes, one more raises.
* **Incompressible is the case that used to fail.** A 4 KB payload of
  high-entropy text — the input that produced the converter's message — now
  produces the module's.
* **zlib's worst case is really its worst case.** The bound the engine sizes
  against is checked against what ``zlib.compress`` actually returns for random
  bytes at and around every derived limit.

Reverting the fix fails this: restore the flat ``_MAX_DATA_BYTES = 4096`` and
drop the ``_encode`` guard, and the reference checks raise the converter's
message instead of the module's and the incompressible-4 KB check reports
``base_encode_bytes`` in the text.

Memory: every input is one JSON payload of at most a few kilobytes, built one
at a time, plus one exact power for the boundary. The run JSON records a peak
RSS of 0.0 MB for this file — it finishes inside the sampler's first tick.
"""

import json
import os
import zlib

from hyperdjango import signing
from hyperdjango.immortal import is_immortal
from hyperdjango.native import base_encode as _base_encode
from hyperdjango.native import base_encode_bytes as _base_encode_bytes
from hyperdjango.native import base_max_digits as BASE_MAX_DIGITS
from hyperdjango.public_id import ALPHANUMERIC_CHARS
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.testkit import check, finish, run_main

SECRET = "signing-ceiling-secret-0123456789abcdef"

#: Every (salt_bytes, pad_to_bucket) shape an engine can be built in, at the
#: extremes of the salt range ``__post_init__`` accepts.
ENGINE_SHAPES: tuple[tuple[int, bool], ...] = (
    (0, False),
    (8, False),
    (32, False),
    (0, True),
    (8, True),
    (32, True),
)

#: JSON string characters that carry close to a full six and a half bits each:
#: printable ASCII without the quote and backslash that would need escaping.
#: Text drawn from these is what zlib can do least with inside a JSON string.
HIGH_ENTROPY_CHARS = "".join(
    chr(code) for code in range(33, 127) if chr(code) not in '"\\'
)


def _engine(salt_bytes: int, pad_to_bucket: bool) -> TokenEngine:
    return TokenEngine(
        keys=[SigningKey(secret=SECRET, version=0)],
        salt_bytes=salt_bytes,
        pad_to_bucket=pad_to_bucket,
    )


def _json_of_length(length: int, alphabet: str) -> dict[str, str]:
    """A one-key dict whose compact JSON encoding is exactly ``length`` bytes."""
    overhead = len('{"d":""}')
    body_len = length - overhead
    raw = os.urandom(body_len)
    body = "".join(alphabet[byte % len(alphabet)] for byte in raw)
    data = {"d": body}
    encoded = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
    assert len(encoded) == length, (len(encoded), length)
    return data


def _payload_digits(token: str) -> int:
    """How many base62 digits the token's payload occupies."""
    return len(token[2 : token.rfind(".")])


def test_the_byte_bound_is_the_converters_digit_bound() -> None:
    """The module's byte ceiling is the widest the converter always writes."""
    widest = signing._MAX_BASE62_BYTES
    check(
        "the extension publishes its digit ceiling",
        isinstance(BASE_MAX_DIGITS, int) and BASE_MAX_DIGITS > 0,
        f"{BASE_MAX_DIGITS!r}",
    )
    check(
        "the module derives its byte ceiling from that number",
        2 ** (8 * widest) <= 62**BASE_MAX_DIGITS,
        f"{widest} bytes",
    )
    check(
        "and takes every byte the digit ceiling allows",
        2 ** (8 * (widest + 1)) > 62**BASE_MAX_DIGITS,
        f"{widest + 1} bytes would not always fit",
    )

    check(
        "the sentinel the token format prepends costs a bit, not a byte",
        widest == signing._MAX_OBFUSCATED_BYTES,
        f"{signing._MAX_OBFUSCATED_BYTES} vs {widest}",
    )
    sentinelled = _base_encode_bytes(
        b"\x01" + b"\xff" * signing._MAX_OBFUSCATED_BYTES, ALPHANUMERIC_CHARS
    )
    check(
        "the widest sentinelled blob the module admits encodes",
        len(sentinelled) <= BASE_MAX_DIGITS,
        f"{len(sentinelled)} digits",
    )

    encoded = _base_encode_bytes(b"\xff" * widest, ALPHANUMERIC_CHARS)
    check(
        "the widest byte string the module admits encodes",
        len(encoded) <= BASE_MAX_DIGITS,
        f"{len(encoded)} digits",
    )
    over_refused = False
    over_message = ""
    try:
        _base_encode_bytes(b"\xff" * (widest + 1), ALPHANUMERIC_CHARS)
    except ValueError as exc:
        over_refused = True
        over_message = str(exc)
    check(
        "one byte more is refused by the converter",
        over_refused,
        over_message,
    )


def test_the_integer_path_has_the_same_ceiling() -> None:
    """``base_encode`` refuses at the same digit count the bytes path does."""
    largest = 62**BASE_MAX_DIGITS - 1
    encoded = _base_encode(largest, ALPHANUMERIC_CHARS)
    check(
        "the largest value writable in the digit ceiling encodes",
        len(encoded) == BASE_MAX_DIGITS,
        f"{len(encoded)} digits",
    )
    refused = False
    message = ""
    try:
        _base_encode(largest + 1, ALPHANUMERIC_CHARS)
    except ValueError as exc:
        refused = True
        message = str(exc)
    check("one more is refused on the integer path", refused, message)

    widest_value = 256**signing._MAX_BASE62_BYTES - 1
    check(
        "the module's byte ceiling holds as an integer too",
        len(_base_encode(widest_value, ALPHANUMERIC_CHARS)) <= BASE_MAX_DIGITS,
    )
    wider_refused = False
    try:
        _base_encode(256 ** (signing._MAX_BASE62_BYTES + 1) - 1, ALPHANUMERIC_CHARS)
    except ValueError:
        wider_refused = True
    check("one byte wider is refused as an integer", wider_refused)


def test_the_derived_bounds_are_pinned() -> None:
    """The number ``_encode`` compares against is read once per token.

    An ordinary integer is an ordinary object, so reading one off a shared
    engine writes a reference count every thread in the process shares. The
    comparison itself is free; the read of its operand is not — unpinned it
    took ``token_encode_ref`` from 2.14 M/s to 646 K/s across twenty-four
    threads. Two integers per engine, each fixed for the life of the class.
    """
    for salt_bytes, pad in ENGINE_SHAPES:
        engine = _engine(salt_bytes, pad)
        shape = f"salt={salt_bytes} pad={pad}"
        check(
            f"{shape}: the payload bound is pinned",
            is_immortal(engine._max_payload_bytes),
            f"{engine._max_payload_bytes}",
        )
        check(
            f"{shape}: the data bound is pinned",
            is_immortal(engine._max_data_bytes),
            f"{engine._max_data_bytes}",
        )


def test_a_payload_at_the_bound_round_trips() -> None:
    """Exactly the engine's bound encodes and decodes, for every engine shape."""
    for salt_bytes, pad in ENGINE_SHAPES:
        engine = _engine(salt_bytes, pad)
        shape = f"salt={salt_bytes} pad={pad}"

        reference = "x" * engine._max_payload_bytes
        token = engine.encode_ref(reference)
        check(
            f"{shape}: a reference at the bound round-trips",
            engine.decode_ref(token) == reference,
        )
        check(
            f"{shape}: and its payload is within the digit ceiling",
            _payload_digits(token) <= BASE_MAX_DIGITS,
            f"{_payload_digits(token)} digits",
        )

        data = _json_of_length(engine._max_data_bytes, HIGH_ENTROPY_CHARS)
        data_token = engine.encode_data(data)
        check(
            f"{shape}: a data payload at the bound round-trips",
            engine.decode_data(data_token) == data,
        )
        check(
            f"{shape}: and its payload is within the digit ceiling",
            _payload_digits(data_token) <= BASE_MAX_DIGITS,
            f"{_payload_digits(data_token)} digits",
        )


def test_one_byte_over_raises_the_modules_own_message() -> None:
    """Past the bound the module refuses, naming the bound, before base62."""
    for salt_bytes, pad in ENGINE_SHAPES:
        engine = _engine(salt_bytes, pad)
        shape = f"salt={salt_bytes} pad={pad}"

        ref_message = ""
        try:
            engine.encode_ref("x" * (engine._max_payload_bytes + 1))
        except ValueError as exc:
            ref_message = str(exc)
        check(
            f"{shape}: a reference one byte over is refused",
            "Token payload too large" in ref_message,
            ref_message,
        )
        check(
            f"{shape}: the reference refusal names the bound",
            str(engine._max_payload_bytes) in ref_message,
            ref_message,
        )
        check(
            f"{shape}: the reference refusal is not the converter's",
            "base_encode" not in ref_message,
            ref_message,
        )

        over = _json_of_length(engine._max_data_bytes + 1, HIGH_ENTROPY_CHARS)
        data_message = ""
        try:
            engine.encode_data(over)
        except ValueError as exc:
            data_message = str(exc)
        check(
            f"{shape}: a data payload one byte over is refused",
            "Data token payload too large" in data_message,
            data_message,
        )
        check(
            f"{shape}: the data refusal names the bound",
            str(engine._max_data_bytes) in data_message,
            data_message,
        )
        check(
            f"{shape}: the data refusal is not the converter's",
            "base_encode" not in data_message,
            data_message,
        )


def test_the_incompressible_four_kilobyte_payload() -> None:
    """The input that produced the converter's message produces the module's."""
    for salt_bytes, pad in ENGINE_SHAPES:
        engine = _engine(salt_bytes, pad)
        shape = f"salt={salt_bytes} pad={pad}"
        message = ""
        try:
            engine.encode_data(_json_of_length(4096, HIGH_ENTROPY_CHARS))
        except ValueError as exc:
            message = str(exc)
        check(
            f"{shape}: 4 KB of high-entropy JSON is refused by the module",
            message.startswith("Data token payload too large"),
            message,
        )


def test_zlibs_documented_worst_case_holds() -> None:
    """The expansion bound the engine sizes against bounds real compression."""
    sizes = [1, 2, 1024, 2033, 2046, 3178, 3191, 4096]
    for salt_bytes, pad in ENGINE_SHAPES:
        engine = _engine(salt_bytes, pad)
        sizes.append(engine._max_data_bytes)
    for size in sorted(set(sizes)):
        raw = os.urandom(size)
        grown = len(zlib.compress(raw, level=6))
        check(
            f"{size} random bytes compress within the bound",
            grown <= signing._zlib_compress_bound(size),
            f"{grown} > {signing._zlib_compress_bound(size)}",
        )


def test_the_padding_bound_matches_the_padding_helper() -> None:
    """``_max_padded_payload`` is read off the rule ``_pad_to_bucket`` applies."""
    for limit in (16, 17, 255, 2047, 2048, 4095, 4096, 4097, 4351, 4352, 3199, 3167):
        widest = signing._max_padded_payload(limit)
        check(
            f"limit {limit}: the widest payload pads to within it",
            len(signing._pad_to_bucket(b"x" * widest)) <= limit,
            f"{widest} pads to {len(signing._pad_to_bucket(b'x' * widest))}",
        )
        check(
            f"limit {limit}: one byte more does not",
            len(signing._pad_to_bucket(b"x" * (widest + 1))) > limit,
        )


def main() -> bool:
    print("=" * 70)
    print("Signing — one ceiling, and the module refuses first")
    print("=" * 70)
    test_the_byte_bound_is_the_converters_digit_bound()
    test_the_integer_path_has_the_same_ceiling()
    test_the_derived_bounds_are_pinned()
    test_a_payload_at_the_bound_round_trips()
    test_one_byte_over_raises_the_modules_own_message()
    test_the_incompressible_four_kilobyte_payload()
    test_zlibs_documented_worst_case_holds()
    test_the_padding_bound_matches_the_padding_helper()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
