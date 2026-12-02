"""An alphabet the encoder cannot represent is refused where it is declared.

`BaseEncoder`'s alphabet is a model's configuration, declared once on a class
and validated by `validate_alphabet`. That function asked three questions — is
it a `str`, does it have at least two characters, are the characters distinct —
and nothing else. The native encoder behind it counts BYTES: `base` is the
alphabet's UTF-8 byte length and a digit is ONE byte of it. Two things followed.

An alphabet with any non-ASCII character was accepted with `BaseEncoder.base`
set to the CHARACTER count while the encoder used the BYTE count, so the two
disagreed and every digit emitted was a fragment of a codepoint. A 24-character
Greek alphabet round-tripped 0 of 10 values: every `encode()` raised
`UnicodeDecodeError` — from inside a request, on the first page that rendered an
object, rather than at the class definition where somebody could have fixed it.
A 40-character mixed alphabet failed 4 of 10, which is worse: it looked like it
worked.

And there was no upper bound at all. `base_decode` builds a digit table of one
`u8` per possible byte value and stores `lookup[byte] = index` for every byte of
the alphabet, so an alphabet past 256 bytes overflowed the `usize -> u8` store.
A 194-CHARACTER alphabet is 294 bytes — well under the "256" two bounds proofs
nearby claimed was already enforced — and `decode()` on it ended the process on
the Debug and ReleaseSafe builds this project ships, on the first request that
named an object by its public id. On ReleaseFast the cast wrapped: alphabet byte
0 and alphabet byte 256 mapped to one digit value, so two different public ids
decoded to one row — an object-reference collision in a scheme whose whole
purpose is opaque object references.

The fix is one ceiling, stated once and asked by every surface.
`MAX_BASE_ALPHABET_BYTES` in `zig/src/string_ops.zig` is 255 — the digit table
reserves `0xFF` for "this byte is not in the alphabet", so the largest digit
VALUE it can hold is 254 — and both `base_encode` and `base_decode` refuse
outside two bytes to that, BEFORE the table is built, so the two directions can
never disagree about what an alphabet is. `hyperdjango.public_id`'s
`MAX_ALPHABET_BYTES` is the same number, and `validate_alphabet` refuses a
non-ASCII alphabet first, which is what makes a character a byte and the two
counts the same number.

These checks prove: the Greek and 194-character alphabets from the report are
refused at construction, by `validate_alphabet` and by `BaseEncoder`, with a
message that names what is wrong; the native ceiling is exactly the number
Python publishes, tested at the boundary in both directions; encode and decode
refuse the same alphabet as each other; and the largest alphabet each surface
does accept still round-trips every value. Reverting either half fails this
file — and under the Debug build reverting the native half ends the process,
which the runner reports as a file that did not complete.

Peak RSS from the run JSON: 0.0 MB over 0 samples — the file finishes inside
the runner's first sampling interval. Nothing here is large: the biggest input
is a 300-byte alphabet, built one at a time.

# hyper-test: unit
"""

from __future__ import annotations

from hyperdjango.native import base_decode, base_encode, build_mode
from hyperdjango.public_id import (
    MAX_ALPHABET_BYTES,
    BaseEncoder,
    validate_alphabet,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: The largest input here is 300 bytes. 512 MiB is far above that and far below
#: the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

#: The two alphabets the report reached the defect with: 100 printable ASCII
#: characters followed by 100 Latin-1 ones (194 characters, 294 bytes) and a
#: 24-character Greek one (48 bytes).
ASCII_PART = "".join(chr(code) for code in range(33, 127))[:100]
LATIN_PART = "".join(chr(0x00C0 + i) for i in range(100))
WIDE_ALPHABET = ASCII_PART + LATIN_PART
GREEK_ALPHABET = "αβγδεζηθικλμνξοπρστυφχψω"

#: Values chosen to cross the encoder's fast paths: zero, one digit, the u64
#: boundary and past it.
VALUES = (0, 1, 61, 62, 1000, 2**32 - 1, 2**53 + 1, 2**63 - 1, 2**64 + 7)


#: Every ASCII character, which is the widest alphabet `validate_alphabet` can
#: accept: the ASCII rule makes a character a byte, and the distinctness rule
#: then puts the ceiling at how many ASCII characters there are.
WIDEST_DECLARABLE = "".join(chr(code) for code in range(128))


def _repeated_ascii(size: int) -> str:
    """`size` ASCII BYTES, repeating — for the native byte ceiling, which does
    not require distinctness and is the only way past 94 printable characters."""
    chars = "".join(chr(code) for code in range(33, 127))
    return (chars * (size // len(chars) + 1))[:size]


def _refusal(fn, *args: object) -> str:
    """What the platform said, or the empty string if it said nothing."""
    try:
        fn(*args)
    except (ValueError, TypeError) as exc:
        return str(exc)
    return ""


def test_a_non_ascii_alphabet_is_refused_where_it_is_declared() -> None:
    """Greek and the 194-character mixed alphabet, on both Python surfaces."""
    for label, alphabet in (
        ("a 24-character Greek alphabet", GREEK_ALPHABET),
        ("a 194-character mixed alphabet", WIDE_ALPHABET),
    ):
        said = _refusal(validate_alphabet, alphabet)
        check(
            f"validate_alphabet refuses {label}",
            "ASCII" in said,
            said or "accepted with no refusal",
        )
        said = _refusal(BaseEncoder, alphabet)
        check(
            f"BaseEncoder refuses {label} at construction",
            "ASCII" in said,
            said or "constructed an encoder",
        )


def test_the_python_ceiling_is_the_native_one() -> None:
    """The number `public_id` publishes is the boundary the encoder enforces."""
    legal = _repeated_ascii(MAX_ALPHABET_BYTES)
    one_over = _repeated_ascii(MAX_ALPHABET_BYTES + 1)

    check(
        f"the native encoder accepts an alphabet of exactly {MAX_ALPHABET_BYTES} bytes",
        bool(base_encode(123456789, legal)),
        f"encoded {base_encode(123456789, legal)!r}",
    )

    for name, fn, args in (
        ("base_encode", base_encode, (123456789, one_over)),
        ("base_decode", base_decode, ("!!", one_over)),
    ):
        said = _refusal(fn, *args)
        check(
            f"{name} refuses one byte over, naming the value and the ceiling",
            str(MAX_ALPHABET_BYTES + 1) in said and str(MAX_ALPHABET_BYTES) in said,
            said or "accepted with no refusal",
        )


def test_encode_and_decode_refuse_the_same_alphabets() -> None:
    """A one-character alphabet and an over-length one, both directions.

    An alphabet one direction accepts and the other refuses is a code that can
    be produced and never read back, which is worse than either refusal.
    """
    for label, alphabet in (
        ("a one-character alphabet", "x"),
        ("an empty alphabet", ""),
        (f"an alphabet of {MAX_ALPHABET_BYTES + 45} bytes", _repeated_ascii(300)),
    ):
        enc = _refusal(base_encode, 42, alphabet)
        dec = _refusal(base_decode, "x", alphabet)
        check(
            f"base_encode and base_decode both refuse {label}",
            bool(enc) and bool(dec),
            f"encode said {enc!r}; decode said {dec!r}",
        )


def test_the_largest_declarable_alphabet_round_trips() -> None:
    """The widest alphabet a model can declare, exercised rather than permitted.

    Refusing a bad alphabet is only half the ceiling; the other half is that
    everything below it still works, so the refusal cannot be mistaken for a
    narrowing of what the encoder can do.
    """
    encoder = BaseEncoder(WIDEST_DECLARABLE)
    check(
        "the widest alphabet a model can declare has a base equal to its length",
        encoder.base == len(WIDEST_DECLARABLE) == len(WIDEST_DECLARABLE.encode()),
        f"base={encoder.base}, characters={len(WIDEST_DECLARABLE)}, "
        f"bytes={len(WIDEST_DECLARABLE.encode())}",
    )
    bad = [n for n in VALUES if encoder.decode(encoder.encode(n)) != n]
    check(
        "and it round-trips every value",
        not bad,
        f"failed for {bad}" if bad else f"{len(VALUES)} values round-tripped",
    )
    check(
        "one character more is impossible to declare, because it cannot be ASCII",
        bool(_refusal(validate_alphabet, WIDEST_DECLARABLE + "\u0100")),
        _refusal(validate_alphabet, WIDEST_DECLARABLE + "\u0100")
        or "accepted a 129-character alphabet",
    )


def test_the_ordinary_alphabets_still_work() -> None:
    """The ceiling did not narrow what the platform actually ships with."""
    for label, alphabet in (
        ("base 2", "01"),
        ("base 16", "0123456789abcdef"),
        ("base 32", "0123456789abcdefghijklmnopqrstuv"),
        (
            "base 62",
            "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
        ),
    ):
        encoder = BaseEncoder(alphabet)
        bad = [n for n in VALUES if encoder.decode(encoder.encode(n)) != n]
        check(
            f"{label} round-trips every value",
            not bad,
            f"failed for {bad}" if bad else "",
        )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
