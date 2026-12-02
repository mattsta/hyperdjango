"""
Hypothesis fuzz tests for HMAC cursor pagination.

Proves correctness properties:
1. encode → decode roundtrip for ALL supported types, single and multi-key
2. ANY byte modification in cursor → decode refuses it (CursorRefused)
3. Direction preserved through roundtrip
4. Values containing the ':' frame separator survive the roundtrip intact

# hyper-test: unit
"""

import base64
import datetime
import sys
import traceback

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hyperdjango.keyset import (
    CursorRefusal,
    CursorRefused,
    decode_cursor,
    encode_cursor,
)

# ---------------------------------------------------------------------------
# Strategies for cursor values by type
# ---------------------------------------------------------------------------

cursor_ints = st.integers(min_value=-(2**53), max_value=2**53)
cursor_strs = st.text(min_size=1, max_size=50)
cursor_floats = st.floats(
    min_value=-1e10, max_value=1e10, allow_nan=False, allow_infinity=False
)
cursor_datetimes = st.datetimes(
    min_value=datetime.datetime(2000, 1, 1), max_value=datetime.datetime(2099, 12, 31)
)
cursor_dates = st.dates(
    min_value=datetime.date(2000, 1, 1), max_value=datetime.date(2099, 12, 31)
)
cursor_uuids = st.uuids()
cursor_decimals = st.decimals(
    min_value=-1e8, max_value=1e8, allow_nan=False, allow_infinity=False, places=4
)

directions = st.sampled_from(["next", "prev"])


# ---------------------------------------------------------------------------
# Property 1: Roundtrip for each type
# ---------------------------------------------------------------------------


@given(direction=directions, value=cursor_ints)
@settings(max_examples=300, deadline=1000)
def test_int_roundtrip(direction, value):
    encoded = encode_cursor(direction, (value,))
    result = decode_cursor(encoded)
    assert result is not None, f"Decode failed for int {value}"
    assert result.direction == direction
    assert result.values == (value,)


@given(direction=directions, value=cursor_strs)
@settings(max_examples=300, deadline=1000)
def test_str_roundtrip(direction, value):
    encoded = encode_cursor(direction, (value,))
    result = decode_cursor(encoded)
    assert result is not None, f"Decode failed for str {value!r}"
    assert result.direction == direction
    assert result.values == (value,)


@given(direction=directions, value=cursor_datetimes)
@settings(max_examples=300, deadline=1000)
def test_datetime_roundtrip(direction, value):
    encoded = encode_cursor(direction, (value,))
    result = decode_cursor(encoded)
    assert result is not None
    assert result.direction == direction
    assert result.values == (value,)


@given(direction=directions, value=cursor_dates)
@settings(max_examples=300, deadline=1000)
def test_date_roundtrip(direction, value):
    encoded = encode_cursor(direction, (value,))
    result = decode_cursor(encoded)
    assert result is not None
    assert result.direction == direction
    assert result.values == (value,)


@given(direction=directions, value=cursor_uuids)
@settings(max_examples=300, deadline=1000)
def test_uuid_roundtrip(direction, value):
    encoded = encode_cursor(direction, (value,))
    result = decode_cursor(encoded)
    assert result is not None
    assert result.direction == direction
    assert result.values == (value,)


@given(direction=directions, value=cursor_decimals)
@settings(max_examples=300, deadline=1000)
def test_decimal_roundtrip(direction, value):
    encoded = encode_cursor(direction, (value,))
    result = decode_cursor(encoded)
    assert result is not None
    assert result.direction == direction
    assert result.values == (value,)


@given(
    direction=directions,
    stamp=cursor_datetimes,
    pk=cursor_ints,
)
@settings(max_examples=300, deadline=1000)
def test_multi_key_roundtrip(direction, stamp, pk):
    """A composite sort key (tiebreaker appended) roundtrips value-for-value."""
    encoded = encode_cursor(direction, (stamp, pk))
    result = decode_cursor(encoded)
    assert result is not None
    assert result.direction == direction
    assert result.values == (stamp, pk)


@given(direction=directions, value=cursor_strs)
@settings(max_examples=300, deadline=1000)
def test_separator_bearing_str_roundtrip(direction, value):
    """A value carrying the ':' frame separator cannot shift the cursor frame."""
    noisy = f"a:{value}:b"
    encoded = encode_cursor(direction, (noisy, 1))
    result = decode_cursor(encoded)
    assert result is not None, f"Decode failed for {noisy!r}"
    assert result.values == (noisy, 1)


# ---------------------------------------------------------------------------
# Property 2: ANY byte modification → a named refusal
# ---------------------------------------------------------------------------


def _refusal(cursor: str) -> CursorRefusal | None:
    """The reason ``decode_cursor`` refuses ``cursor`` with (None: decoded)."""
    try:
        decode_cursor(cursor)
    except CursorRefused as exc:
        return exc.reason
    return None


@given(
    value=cursor_ints,
    flip_pos=st.integers(min_value=0, max_value=200),
)
@settings(max_examples=500, deadline=1000)
def test_tamper_rejected(value, flip_pos):
    """ANY change to the decoded payload → a refusal, never a value.

    We tamper with the raw payload bytes (before base64) to avoid false
    positives from base64 redundant bits. The HMAC covers the raw payload,
    so changing any payload byte invalidates the signature (or, where the
    change breaks the frame or its UTF-8, the cursor is malformed).
    """
    encoded = encode_cursor("next", (value,))
    raw = base64.urlsafe_b64decode(encoded)

    assume(flip_pos < len(raw))

    # Flip one byte in the raw payload
    tampered_raw = bytearray(raw)
    tampered_raw[flip_pos] = (tampered_raw[flip_pos] + 1) % 256
    assume(tampered_raw != raw)

    tampered = base64.urlsafe_b64encode(bytes(tampered_raw)).decode()

    assert _refusal(tampered) in (CursorRefusal.SIGNATURE, CursorRefusal.MALFORMED), (
        f"Tampered cursor was not refused! pos={flip_pos}"
    )


# ---------------------------------------------------------------------------
# Property 3: Random garbage → always refused
# ---------------------------------------------------------------------------


@given(garbage=st.binary(min_size=1, max_size=100))
@settings(max_examples=300, deadline=1000)
def test_garbage_rejected(garbage):
    """Random bytes as cursor string → decode refuses it, by name."""
    assert _refusal(garbage.decode("latin-1", errors="replace")) is not None


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def run_tests():
    print("\n── HMAC Cursor Pagination Hypothesis Fuzz Tests ──\n")

    tests = [
        ("int roundtrip", test_int_roundtrip),
        ("str roundtrip", test_str_roundtrip),
        ("datetime roundtrip", test_datetime_roundtrip),
        ("date roundtrip", test_date_roundtrip),
        ("uuid roundtrip", test_uuid_roundtrip),
        ("decimal roundtrip", test_decimal_roundtrip),
        ("multi-key roundtrip", test_multi_key_roundtrip),
        ("separator-bearing str roundtrip", test_separator_bearing_str_roundtrip),
        ("tamper rejected", test_tamper_rejected),
        ("garbage rejected", test_garbage_rejected),
    ]

    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            print(f"  PASS: {name}")
            passed += 1
        except Exception as e:
            print(f"  FAIL: {name}: {e}")
            traceback.print_exc()
            failed += 1

    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"Cursor fuzz: {passed}/{total} passed")
    if failed:
        sys.exit(1)
    else:
        print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
