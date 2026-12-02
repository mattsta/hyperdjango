"""
Audit: test ALL Zig native functions with "s#" format for non-UTF-8 resilience.

Each function that accepts user-facing strings must handle latin-1 encoded
bytes from ASGI without crashing. This is the same bug class as the
parse_query_string fix — systematically verify no other functions have it.

A second axis covers `str` objects holding lone surrogates. Those cannot be
encoded to UTF-8 at all, so PyUnicode_AsUTF8 returns NULL and sets
UnicodeEncodeError. A native function that dereferences that NULL takes down
the whole process, which no in-process assertion can observe — so every batch
entry point is exercised in a child interpreter and the exit status is the
assertion.

# hyper-test: unit
"""

import subprocess
import sys
from typing import Annotated

from hyperdjango._hyperdjango_native import (
    html_escape_native,
    json_loads_native,
    parse_cookies_native,
    url_decode_bytes_native,
    url_decode_native,
    url_encode_native,
    validate_batch_direct,
    validate_email_batch,
    validate_int_batch_simd,
    validate_model_batch,
    validate_string_length_batch,
)

from hyperdjango.validation.core.fields import Field
from hyperdjango.validation.core.model import BaseModel

# Latin-1 strings that contain bytes 0x80-0xFF (valid latin-1, NOT valid UTF-8)
LATIN1_INPUTS = [
    "\xa0",  # non-breaking space
    "\xff",  # ÿ
    "\x80",  # C1 control
    "\xc0",  # À in latin-1 but invalid UTF-8 start
    "café\xa0test",  # mixed valid + invalid
    "\xa0\xa1\xa2",  # multiple high bytes
    "key=\xa0value",  # query-string-like
    "a=\xff&b=\xfe",  # multi-param with high bytes
]

# `str` values that no codec can encode: PyUnicode_AsUTF8 returns NULL for these.
SURROGATE_INPUTS = [
    "\ud800",  # lone high surrogate
    "a\udfffb",  # lone low surrogate between ASCII
    "\udc80",  # the byte 0x80 as surrogateescape produces it
]


class _AuditUser(BaseModel):
    """Model whose compiled specs drive the validate_model_batch child run."""

    name: Annotated[str, Field(min_length=1, max_length=100)]
    age: Annotated[int, Field(ge=0, le=150)]


def _surrogate_users() -> list[dict[str, str | int]]:
    return [{"name": s, "email": s, "age": 25} for s in SURROGATE_INPUTS]


# Every native *_batch entry point, called with un-encodable str content in
# every position that reaches a PyUnicode_AsUTF8 call (values AND spec types).
SURROGATE_BATCH_CALLS = {
    "validate_int_batch_simd": lambda: validate_int_batch_simd(SURROGATE_INPUTS, 0, 10),
    "validate_string_length_batch": lambda: validate_string_length_batch(
        SURROGATE_INPUTS, 0, 10
    ),
    "validate_email_batch": lambda: validate_email_batch(SURROGATE_INPUTS),
    "validate_batch_direct": lambda: validate_batch_direct(
        _surrogate_users(),
        {
            "name": ("string", 1, 100),
            "email": ("email",),
            "age": ("int", 18, 120),
        },
    ),
    "validate_batch_direct_spec_type": lambda: validate_batch_direct(
        [{"x": 1}], {"x": ("\ud800",)}
    ),
    "validate_model_batch": lambda: validate_model_batch(
        [{"name": s, "age": 25} for s in SURROGATE_INPUTS],
        _AuditUser.__dhi_compiled_specs__,
    ),
}


def _run_surrogate_child(name: str) -> int:
    """Run one batch entry point over SURROGATE_INPUTS in a child interpreter.

    A NULL dereference is a SIGSEGV, which cannot be caught in-process — the
    child's exit status is the only observable signal.
    """
    proc = subprocess.run(
        [sys.executable, __file__, "--surrogate-child", name],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        print(f"    child exit={proc.returncode}")
        if proc.stderr.strip():
            print(f"    stderr: {proc.stderr.strip().splitlines()[-1]}")
    return proc.returncode


def test_surrogate_batch_entry_points() -> tuple[int, int]:
    """Every *_batch entry point must survive un-encodable str input."""
    print("\n── Lone-Surrogate Audit: native batch entry points ──\n")
    passed = 0
    failed = 0
    for name in SURROGATE_BATCH_CALLS:
        if _run_surrogate_child(name) == 0:
            print(f"  PASS: {name}")
            passed += 1
        else:
            print(f"  FAIL: {name} — child did not exit cleanly")
            failed += 1
    return passed, failed


def test_function(name, func, inputs, expect_crash=False):
    """Test a function with latin-1 inputs. Reports pass/fail."""
    crashes = []
    for inp in inputs:
        try:
            result = func(inp)
        except (UnicodeDecodeError, UnicodeEncodeError) as e:
            crashes.append((inp, str(e)))
        except Exception:
            # Other errors are OK (e.g., invalid JSON)
            pass

    if crashes:
        print(f"  FAIL: {name} — {len(crashes)} crashes on non-UTF-8 input")
        for inp, err in crashes[:3]:
            print(f"    {inp!r}: {err}")
        return False
    else:
        print(f"  PASS: {name}")
        return True


def run_tests():
    print("\n── Zig 's#' Format Audit: Non-UTF-8 Resilience ──\n")

    passed = 0
    failed = 0

    tests = [
        ("html_escape_native", html_escape_native, LATIN1_INPUTS),
        ("url_encode_native", url_encode_native, LATIN1_INPUTS),
        ("url_decode_native", url_decode_native, LATIN1_INPUTS),
        ("parse_cookies_native", parse_cookies_native, LATIN1_INPUTS),
        (
            "json_loads_native (invalid JSON OK)",
            json_loads_native,
            ['"\xa0"', '"\xff"'],
        ),
    ]

    for name, func, inputs in tests:
        if test_function(name, func, inputs):
            passed += 1
        else:
            failed += 1

    # Regression tests for specific failures found
    print("\n── Regression Tests ──\n")

    # url_decode of an escape that decodes to bytes that are not UTF-8 is a
    # named refusal, not a Latin-1 reading: %A0 once came back as "\xa0", and
    # %C2%A0 (the UTF-8 for that same character) did too, so the caller could
    # not tell the two byte strings apart. url_decode_bytes gives the octets.
    for encoded, octets in (("%A0", b"\xa0"), ("%FF%80%A0", b"\xff\x80\xa0")):
        try:
            result = url_decode_native(encoded)
        except UnicodeDecodeError as e:
            if "percent-decoded text" in e.reason:
                print(f"  PASS: url_decode {encoded} refused by name")
                passed += 1
            else:
                print(f"  FAIL: url_decode {encoded} refused without naming it: {e}")
                failed += 1
        else:
            print(
                f"  FAIL: url_decode {encoded} answered {result!r} instead of refusing"
            )
            failed += 1
        got = url_decode_bytes_native(encoded)
        if got == octets:
            print(f"  PASS: url_decode_bytes {encoded} gives the octets")
            passed += 1
        else:
            print(f"  FAIL: url_decode_bytes {encoded} gave {got!r}, want {octets!r}")
            failed += 1

    surrogate_passed, surrogate_failed = test_surrogate_batch_entry_points()
    passed += surrogate_passed
    failed += surrogate_failed

    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"s# audit: {passed}/{total} passed")
    if failed:
        print(f"FAILURES: {failed} — these functions need the non-UTF-8 fallback fix")
        sys.exit(1)
    else:
        print("ALL PASSED — no additional non-UTF-8 vulnerabilities found")


def _child_main() -> None:
    """Entry point for the spawned surrogate child (see _run_surrogate_child)."""
    name = sys.argv[2]
    SURROGATE_BATCH_CALLS[name]()
    # Make the child prove no exception is left pending: CPython reports a
    # pending exception on a returning call as SystemError on the NEXT call.
    validate_email_batch(["a@b.com"])


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--surrogate-child":
        _child_main()
    else:
        run_tests()
