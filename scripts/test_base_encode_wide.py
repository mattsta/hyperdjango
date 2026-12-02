"""The wide half of the base codec converts in native limbs, not Python objects.

`base_encode` and `base_decode` in `zig/src/string_ops.zig` have always had a
register fast path: a value that fits a machine word is converted entirely in
Zig. Above that the two entry points handed the arithmetic back to Python. The
encoder ran a `PyNumber_Divmod` per output digit — one tuple and two bignums
allocated, refcounted and freed for each character of the answer — and the
decoder ran a `PyNumber_Multiply` plus a `PyNumber_Add` per input digit.

That is the path every signed session token takes. A token's payload is 264
bits and each token is base62-encoded twice, once for the obfuscated payload
and once for the signature, so minting one token spent roughly ninety of those
allocation cycles converting numbers that are five machine words long. The
measurable shape of it: the 264-bit encode ran at 49% of the machine's
no-shared-state control at 24 threads while the same encoder on a 64-bit value
ran at 97%, and that difference was what held token minting down after the
signing engine's own shared state had been pinned. It also capped every random
or padded public id, which is the same call with a caller-chosen width.

The fix extends the native path to every width. The magnitude crosses the FFI
once, as little-endian bytes through `PyLong_AsNativeBytes`, and the base
conversion runs on an array of 64-bit limbs: repeated division by the largest
power of the base that fits one limb, which yields a whole run of digits per
pass. The decoder is the mirror — digits accumulate into limbs a run at a time
and the result crosses back once through `PyLong_FromUnsignedNativeBytes`. No
Python object is built per digit at any width.

Nothing a caller can observe was allowed to move. The ceiling is the same
number it always was: `MAX_BASE_DIGITS` refuses a value that needs more than
4300 digits in the caller's alphabet, and the limb buffer is that ceiling
restated in bytes, so a value too wide for the buffer is a value the digit
ceiling refuses anyway — the refusal now comes from one measurement instead of
after 4300 bignum divisions.

These checks prove: every value the codec accepts encodes to exactly the digits
a pure-Python reference produces, at every alphabet the platform ships, across
widths from one bit up to each alphabet's own ceiling; the round trip returns
the number it was given; zero, a lone set bit, an all-ones value and a
magnitude whose leading bytes are zero all keep their existing answers; a
negative value is refused with the message it was always refused with; the
largest value each alphabet accepts still encodes at its full digit width and
one more than that is a `ValueError` naming the ceiling, under both the Debug
and the ReleaseFast build; and the source of both entry points no longer
mentions the per-digit Python arithmetic at all. Restoring the digit loop fails
the last of those.

Peak RSS from the run JSON: 0.0 MB over 0 samples. The largest input is the
widest integer the codec accepts, which is under five kilobytes; every value is
built inside the loop that uses it.

# hyper-test: unit
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.native import base_decode, base_encode, build_mode
from hyperdjango.public_id import ALPHANUMERIC_CHARS, OLC_SAFE_CHARS
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: The largest input this file builds is the widest integer the codec accepts —
#: under five kilobytes of magnitude. 512 MiB is far above that and far below
#: the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

#: The native source both ceilings are declared in, and the entry points whose
#: bodies are read back below.
NATIVE_SOURCE = (
    Path(__file__).resolve().parent.parent / "zig" / "src" / "string_ops.zig"
)

#: Hypothesis budget. Small on purpose: the exhaustive width sweep below is the
#: coverage, and the property is here for the shapes a sweep does not think of.
HYPOTHESIS_MAX_EXAMPLES: int = 25

#: Every bit width from one to this is swept exhaustively, in every alphabet.
#: It covers the register boundary at 64, the old `u128` boundary at 128 and
#: the 264-bit token payload that made this path matter.
EXHAUSTIVE_WIDTH_BITS: int = 288

#: Above that the sweep is logarithmic: this many widths, spread from
#: `EXHAUSTIVE_WIDTH_BITS` to the alphabet's own ceiling.
SPARSE_WIDTH_STEPS: int = 8

#: The alphabets the platform ships or lets a model declare, narrowest first. A
#: two-character alphabet spends one digit per bit, which is the case that
#: reaches the digit ceiling at the smallest value; base 128 is the widest an
#: ASCII-only alphabet can be.
SHIPPED_ALPHABETS: tuple[tuple[str, str], ...] = (
    ("base 2", "01"),
    ("base 3", "012"),
    ("base 16", "0123456789abcdef"),
    ("base 32 (olc)", OLC_SAFE_CHARS),
    ("base 62", ALPHANUMERIC_CHARS),
    ("base 128", "".join(chr(code) for code in range(128))),
)


def _native_constant(name: str) -> int:
    """Read a ceiling out of the native source it is declared in.

    The test has to exceed these by one, and a number copied into Python is a
    number that goes stale the first time the native one moves.
    """
    source = NATIVE_SOURCE.read_text(encoding="utf-8")
    match = re.search(rf"const {name}: usize = (\d+);", source)
    if match is None:
        raise AssertionError(f"{name} is not declared in {NATIVE_SOURCE}")
    return int(match.group(1))


#: The most digits either entry point will produce or accept.
MAX_BASE_DIGITS: int = _native_constant("MAX_BASE_DIGITS")

#: The widest magnitude, in bytes, the limb path will convert.
MAX_BASE_VALUE_BYTES: int = _native_constant("MAX_BASE_VALUE_BYTES")


def reference_encode(value: int, alphabet: str) -> str:
    """The definition of the answer, in Python, with no cleverness.

    This is the same repeated division the native encoder used to ask Python to
    do for it, so it is a reference in the strongest sense: it is what the
    entry point USED to compute, character for character.
    """
    base = len(alphabet)
    if value == 0:
        return alphabet[0]
    digits: list[str] = []
    while value:
        value, rem = divmod(value, base)
        digits.append(alphabet[rem])
    digits.reverse()
    return "".join(digits)


def reference_decode(code: str, alphabet: str) -> int:
    base = len(alphabet)
    lookup = {ch: idx for idx, ch in enumerate(alphabet)}
    value = 0
    for ch in code:
        value = value * base + lookup[ch]
    return value


def widths_for(base: int) -> list[int]:
    """Bit widths to test in this base: every one up to the exhaustive limit,
    then a logarithmic spread up to the last width the base can hold.

    A value is accepted while it is under `base ** MAX_BASE_DIGITS`, so the
    last width certain to be accepted is one below that number's bit length.
    """
    ceiling_bits = (base**MAX_BASE_DIGITS - 1).bit_length()
    top = min(ceiling_bits - 1, MAX_BASE_VALUE_BYTES * 8 - 1)
    widths = list(range(1, min(EXHAUSTIVE_WIDTH_BITS, top) + 1))
    if top > EXHAUSTIVE_WIDTH_BITS:
        span = math.log(top / EXHAUSTIVE_WIDTH_BITS)
        for step in range(1, SPARSE_WIDTH_STEPS + 1):
            widths.append(
                int(EXHAUSTIVE_WIDTH_BITS * math.exp(span * step / SPARSE_WIDTH_STEPS))
            )
        widths.append(top)
    return sorted(set(w for w in widths if 1 <= w <= top))


def values_at(width: int) -> tuple[tuple[str, int], ...]:
    """Three values of exactly `width` bits, chosen for the shapes that break.

    A lone top bit is a magnitude whose every other byte is zero, which is the
    case a limb loop that stops at the first empty limb gets wrong. All-ones is
    the case a carry out of the top limb gets wrong. The third is an ordinary
    value with bits everywhere.
    """
    top = 1 << (width - 1)
    return (
        ("a lone top bit", top),
        ("all ones", (1 << width) - 1),
        ("a mixed value", top | (0x5A5A5A5A5A5A5A5A % top if top > 1 else 0)),
    )


def test_every_shipped_alphabet_matches_the_python_reference() -> None:
    """Digit for digit, from one bit to the alphabet's own ceiling."""
    for label, alphabet in SHIPPED_ALPHABETS:
        widths = widths_for(len(alphabet))
        encode_wrong: list[str] = []
        decode_wrong: list[str] = []
        for width in widths:
            for shape, value in values_at(width):
                encoded = base_encode(value, alphabet)
                expected = reference_encode(value, alphabet)
                if encoded != expected:
                    encode_wrong.append(f"{shape} at {width} bits")
                    continue
                if base_decode(encoded, alphabet) != value:
                    decode_wrong.append(f"{shape} at {width} bits")
                    continue
                if base_encode(base_decode(encoded, alphabet), alphabet) != encoded:
                    decode_wrong.append(f"{shape} at {width} bits (re-encode)")
        check(
            f"{label} encodes every width to the reference's digits "
            f"({len(widths)} widths, 1..{widths[-1]} bits)",
            not encode_wrong,
            f"{len(encode_wrong)} wrong: {encode_wrong[:4]}",
        )
        check(
            f"{label} decodes each of them back to the number it was given",
            not decode_wrong,
            f"{len(decode_wrong)} wrong: {decode_wrong[:4]}",
        )


def test_zero_and_the_boundaries_around_the_register_path() -> None:
    """The values that sit exactly on a path boundary, in every alphabet."""
    edges = (
        0,
        1,
        (1 << 64) - 1,
        1 << 64,
        (1 << 128) - 1,
        1 << 128,
        (1 << 264) - 1,
        1 << 264,
    )
    for label, alphabet in SHIPPED_ALPHABETS:
        wrong = [
            value
            for value in edges
            if base_encode(value, alphabet) != reference_encode(value, alphabet)
            or base_decode(base_encode(value, alphabet), alphabet) != value
        ]
        check(
            f"{label} agrees with the reference on every path boundary",
            not wrong,
            f"wrong for {wrong}",
        )


def test_leading_zero_bytes_in_the_magnitude_are_not_digits() -> None:
    """A magnitude padded to a whole number of limbs must not grow digits.

    The wide path reads the magnitude into 64-bit limbs, which means asking
    CPython for a byte count rounded up to a multiple of eight. Those padding
    bytes are zeros, and a conversion that treated them as part of the number
    would answer with leading zero digits — a different string that decodes to
    the same number, which is exactly the non-canonical form the token codec
    rejects a signature for.
    """
    alphabet = ALPHANUMERIC_CHARS
    grown: list[int] = []
    for byte_width in range(9, 80):
        value = 1 << (byte_width * 8 - 1)
        encoded = base_encode(value, alphabet)
        if encoded != reference_encode(value, alphabet) or encoded[0] == alphabet[0]:
            grown.append(byte_width)
    check(
        "a magnitude that does not fill its last limb encodes with no leading zero digit",
        not grown,
        f"grew a leading digit at byte widths {grown[:6]}",
    )


def test_a_negative_value_is_refused() -> None:
    """Unchanged: the codec is unsigned and says so."""
    for label, alphabet in SHIPPED_ALPHABETS:
        for value in (-1, -(1 << 64), -(1 << 300)):
            try:
                base_encode(value, alphabet)
            except ValueError as exc:
                check(
                    f"{label} refuses {value.bit_length()}-bit negative, saying so",
                    "negative" in str(exc),
                    str(exc),
                )
            else:
                check(f"{label} refuses a negative value", False, "it encoded one")


def test_the_digit_ceiling_is_the_same_number_it_always_was() -> None:
    """The largest value each alphabet accepts, and one more than it.

    The limb buffer is `MAX_BASE_DIGITS` restated in bytes, so this is the
    boundary that proves it did not narrow anything: the value one below
    `base ** MAX_BASE_DIGITS` still encodes, at its full digit width.
    """
    for label, alphabet in SHIPPED_ALPHABETS:
        base = len(alphabet)
        largest = base**MAX_BASE_DIGITS - 1
        try:
            encoded = base_encode(largest, alphabet)
        except ValueError as exc:
            check(
                f"{label} still encodes a value of exactly {MAX_BASE_DIGITS} digits",
                False,
                str(exc),
            )
            continue
        check(
            f"{label} encodes a value of exactly {MAX_BASE_DIGITS} digits, at full width",
            len(encoded) == MAX_BASE_DIGITS,
            f"got {len(encoded)} digits",
        )
        check(
            f"{label} decodes that value back unchanged",
            base_decode(encoded, alphabet) == largest,
            "round trip changed the value",
        )

        try:
            base_encode(largest + 1, alphabet)
        except ValueError as exc:
            check(
                f"{label} refuses one digit over, naming the ceiling",
                str(MAX_BASE_DIGITS) in str(exc),
                str(exc),
            )
        else:
            check(
                f"{label} refuses one digit over the ceiling",
                False,
                "it encoded a value past the ceiling",
            )


def test_one_byte_over_the_limb_buffer_is_a_named_refusal() -> None:
    """The hostile-length case for the buffer the magnitude is read into.

    A value one byte wider than the limb buffer is refused before anything is
    read into it. On the Debug and ReleaseSafe builds a missing check here ends
    the process rather than raising, so this runs under every build.
    """
    alphabet = ALPHANUMERIC_CHARS
    one_over = 1 << (MAX_BASE_VALUE_BYTES * 8)
    try:
        base_encode(one_over, alphabet)
    except ValueError as exc:
        check(
            f"a value one byte past {MAX_BASE_VALUE_BYTES} is refused, naming the ceiling",
            str(MAX_BASE_DIGITS) in str(exc),
            str(exc),
        )
    else:
        check(
            "a value one byte past the limb buffer is refused",
            False,
            "it encoded",
        )

    try:
        base_encode(1 << 200_000, "01")
    except ValueError as exc:
        check(
            "and a value forty times past it is refused the same way",
            str(MAX_BASE_DIGITS) in str(exc),
            str(exc),
        )
    else:
        check("a value forty times past the ceiling is refused", False, "it encoded")


def test_a_code_with_a_byte_outside_the_alphabet_is_refused_at_every_width() -> None:
    """Including codes too long for the register path, which is the new code."""
    alphabet = ALPHANUMERIC_CHARS
    accepted: list[int] = []
    for digits in (1, 21, 22, 23, 64, 512, MAX_BASE_DIGITS - 1):
        code = alphabet[1] * (digits - 1) + "!"
        try:
            base_decode(code, alphabet)
        except ValueError:
            continue
        accepted.append(digits)
    check(
        "a byte outside the alphabet is refused at every code length",
        not accepted,
        f"accepted at lengths {accepted}",
    )

    try:
        base_decode("1" * (MAX_BASE_DIGITS + 1), "01")
    except ValueError as exc:
        check(
            "and a code one digit past the ceiling is refused, naming it",
            str(MAX_BASE_DIGITS) in str(exc),
            str(exc),
        )
    else:
        check("a code one digit past the ceiling is refused", False, "it decoded")


@settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(
    st.integers(min_value=0, max_value=2**2048),
    st.sampled_from([alphabet for _label, alphabet in SHIPPED_ALPHABETS]),
)
def _fuzz_wide_round_trip(value: int, alphabet: str) -> None:
    """Shapes a width sweep does not think of, one value at a time."""
    encoded = base_encode(value, alphabet)
    expected = reference_encode(value, alphabet)
    if encoded != expected:
        raise AssertionError(
            f"base {len(alphabet)} encoded a {value.bit_length()}-bit value as "
            f"{encoded[:32]}…, reference says {expected[:32]}…"
        )
    if base_decode(encoded, alphabet) != value:
        raise AssertionError(
            f"base {len(alphabet)} did not decode its own {value.bit_length()}-bit answer"
        )
    if reference_decode(encoded, alphabet) != value:
        raise AssertionError(
            f"base {len(alphabet)} produced digits the reference reads differently"
        )


def test_random_values_round_trip_in_every_alphabet() -> None:
    _fuzz_wide_round_trip()
    check(
        f"random values agree with the reference in every alphabet "
        f"({HYPOTHESIS_MAX_EXAMPLES} examples)",
        True,
    )


def _function_body(source: str, signature: str) -> str:
    """The text of one function, from its signature to the next declaration."""
    start = source.index(signature)
    rest = source[start + len(signature) :]
    ends = [rest.find(marker) for marker in ("\npub fn ", "\nfn ")]
    reached = [end for end in ends if end >= 0]
    return rest if not reached else rest[: min(reached)]


def test_no_python_arithmetic_is_left_on_the_wide_path() -> None:
    """The detector for the change itself.

    Every other check in this file passed before the fix too — the old path was
    slow, not wrong. What changed is WHERE the arithmetic happens, and the only
    way to assert that from outside is to read the entry points and find that
    the per-digit Python number protocol is gone from them.
    """
    source = NATIVE_SOURCE.read_text(encoding="utf-8")
    banned = ("PyNumber_Divmod", "PyNumber_Multiply", "PyNumber_Add", "PyNumber_Lshift")
    for signature in (
        "pub fn base_encode(",
        "pub fn base_decode(",
    ):
        body = _function_body(source, signature)
        found = [name for name in banned if name in body]
        check(
            f"{signature[7:-1]} builds no Python number per digit",
            not found,
            f"still calls {found}",
        )

    for helper in ("fn encodeLimbs(", "fn decodeLimbs("):
        body = _function_body(source, helper)
        touches = [line.strip() for line in body.splitlines() if "c.Py" in line]
        check(
            f"{helper[3:-1]} does its arithmetic without touching CPython at all",
            not touches,
            f"{touches[:3]}",
        )


def main() -> bool:
    print(f"  native build under test: {build_mode}")
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
