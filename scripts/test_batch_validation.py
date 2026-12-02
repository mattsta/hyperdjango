#!/usr/bin/env python3
"""Test SIMD batch validation end-to-end."""

# hyper-test: unit

import time
import traceback
from typing import Annotated

from hyperdjango import _hyperdjango_native as native
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.batch import (
    validate_emails_batch,
    validate_ints_batch,
    validate_model_batch,
    validate_strings_batch,
    validate_users_batch,
)
from hyperdjango.validation.core.fields import Field
from hyperdjango.validation.core.model import BaseModel

# Capability report only — every validate_*_batch has a pure-Python fallback, so
# a missing native symbol changes the path taken, not the expected results.
print(f"validate_int_batch_simd: {hasattr(native, 'validate_int_batch_simd')}")
print(f"validate_batch_direct: {hasattr(native, 'validate_batch_direct')}")
print(f"validate_model_batch: {hasattr(native, 'validate_model_batch')}")


class User(BaseModel):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    age: Annotated[int, Field(ge=0, le=150)]
    score: float = 0.0


# ── validate_ints_batch ───────────────────────────────────────────────────────


def test_ints_batch() -> None:
    values = [25, 30, 150, 18, 90, -5, 0, 120, 121, 17]
    result = validate_ints_batch(values, 18, 120)
    assert result.total_count == 10
    assert result.results == [
        True,
        True,
        False,
        True,
        True,
        False,
        False,
        True,
        False,
        False,
    ]
    assert result.valid_count == 5
    assert result.invalid_count == 5
    assert result.get_invalid_indices() == [2, 5, 6, 8, 9]
    check("validate_ints_batch works", True)

    # Edge case: empty
    result = validate_ints_batch([], 0, 100)
    assert result.is_all_valid()
    assert result.total_count == 0
    check("validate_ints_batch empty", True)


# ── validate_strings_batch ────────────────────────────────────────────────────


def test_strings_batch() -> None:
    strings = ["hello", "", "a" * 101, "ok", "x"]
    result = validate_strings_batch(strings, 1, 100)
    assert result.results == [True, False, False, True, True]
    assert result.valid_count == 3
    check("validate_strings_batch works", True)


# ── validate_emails_batch ─────────────────────────────────────────────────────


def test_emails_batch() -> None:
    emails = [
        "alice@example.com",
        "bob@test.org",
        "invalid",
        "no-at-sign",
        "has@dot.co",
        "@nodomain",
        "trailing@.",
    ]
    result = validate_emails_batch(emails)
    assert result.results[0] == True  # alice@example.com
    assert result.results[1] == True  # bob@test.org
    assert result.results[2] == False  # invalid
    assert result.results[3] == False  # no-at-sign
    assert result.results[4] == True  # has@dot.co
    assert result.results[5] == False  # @nodomain
    check("validate_emails_batch works", True)


# ── validate_users_batch ──────────────────────────────────────────────────────


def test_users_batch() -> None:
    users = [
        {"name": "Alice", "email": "alice@example.com", "age": 25},
        {"name": "Bob", "email": "bob@test.org", "age": 30},
        {"name": "", "email": "empty@name.com", "age": 25},  # invalid: empty name
        {"name": "Charlie", "email": "invalid-email", "age": 25},  # invalid: bad email
        {"name": "Dave", "email": "dave@ok.com", "age": 15},  # invalid: too young
        {"name": "Eve", "email": "eve@ok.com", "age": 130},  # invalid: too old
    ]
    result = validate_users_batch(users)
    assert result.results == [True, True, False, False, False, False]
    assert result.valid_count == 2
    check("validate_users_batch works", True)


# ── validate_model_batch ──────────────────────────────────────────────────────


def test_model_batch() -> None:
    data = [
        {"name": "Alice", "age": 25, "score": 95.5},
        {"name": "Bob", "age": 30},
        {"name": "", "age": 25},  # invalid: empty name
        {"name": "Charlie", "age": -1},  # invalid: negative age
        {"name": "Dave", "age": 200},  # invalid: age > 150
    ]
    results = validate_model_batch(data, User)
    assert results[0] is None, f"Expected None, got {results[0]}"  # valid
    assert results[1] is None, f"Expected None, got {results[1]}"  # valid (default)
    assert results[2] is not None  # error: empty name
    assert results[3] is not None  # error: negative age
    assert results[4] is not None  # error: age > 150
    check("validate_model_batch works", True)


# ── Un-encodable str inputs ───────────────────────────────────────────────────

# A `str` holding a lone surrogate cannot be encoded to UTF-8: CPython's
# PyUnicode_AsUTF8 returns NULL and sets UnicodeEncodeError. Such a str reaches
# the batch validators from URL path segments (decoded with surrogateescape),
# from os.fsdecode'd filenames and from stdlib json.loads — so they must score
# invalid, never crash, and never leave a pending exception behind.
SURROGATE_INPUTS = ["\ud800", "a\udfffb", "\udc80"]


def test_surrogate_emails_batch() -> None:
    result = validate_emails_batch(["\ud800", "a@b.com"])
    assert result.results == [False, True], result.results
    assert result.valid_count == 1

    # A pending exception left behind by the previous call surfaces here as
    # SystemError("returned a result with an exception set").
    follow_up = validate_emails_batch(["a@b.com"])
    assert follow_up.results == [True], follow_up.results
    check("validate_emails_batch scores lone surrogates invalid", True)

    all_surrogates = validate_emails_batch(SURROGATE_INPUTS)
    assert all_surrogates.results == [False, False, False], all_surrogates.results
    check("validate_emails_batch rejects every un-encodable str", True)


def test_surrogate_users_batch() -> None:
    users = [
        {"name": "Alice", "email": "alice@example.com", "age": 25},
        {"name": "Mallory", "email": "\ud800", "age": 25},
        {"name": "\udc80", "email": "bob@test.org", "age": 30},
    ]
    result = validate_users_batch(users)
    # Only the email spec encodes, so the surrogate name (1 code point, within
    # [1, 100]) still passes while the surrogate email is rejected.
    assert result.results == [True, False, True], result.results

    follow_up = validate_users_batch(
        [{"name": "Alice", "email": "alice@example.com", "age": 25}]
    )
    assert follow_up.results == [True], follow_up.results
    check("validate_users_batch survives un-encodable str fields", True)


def test_surrogate_strings_and_ints_batch() -> None:
    # String length counts code points, so surrogates are measurable and valid.
    lengths = validate_strings_batch(SURROGATE_INPUTS, 1, 10)
    assert lengths.results == [True, True, True], lengths.results

    # A str is not an int — every entry is rejected, with no pending exception.
    ints = validate_ints_batch(SURROGATE_INPUTS, 0, 10)
    assert ints.results == [False, False, False], ints.results
    check("string/int batches survive un-encodable str", True)


def test_surrogate_model_batch() -> None:
    data = [
        {"name": "Alice", "age": 25},
        {"name": "\ud800", "age": 25},
        {"name": "Bob", "age": 30},
    ]
    results = validate_model_batch(data, User)
    assert results[0] is None, results[0]
    # A lone surrogate has no UTF-8 form, so no column and no JSON writer can
    # hold it: a str field refuses it, naming why, and the batch carries on.
    assert results[1] == [
        ("name", "String contains a lone surrogate, which is not valid Unicode text")
    ], results[1]
    assert results[2] is None, results[2]
    check("validate_model_batch refuses an un-encodable str and survives it", True)


def test_surrogate_spec_key() -> None:
    # The spec's own type string is read with PyUnicode_AsUTF8 too. A spec built
    # from un-encodable text must be skipped, not dereferenced through NULL.
    results, valid_count = native.validate_batch_direct([{"x": 1}], {"x": ("\ud800",)})
    assert results == [True], results
    assert valid_count == 1

    follow_up = validate_emails_batch(["a@b.com"])
    assert follow_up.results == [True], follow_up.results
    check("validate_batch_direct skips un-encodable spec types", True)


# ── Both engines, one corpus ──────────────────────────────────────────────────

# validate_emails_batch has two implementations: the SIMD scanner in the native
# extension and the regex fallback. They must agree on every input, or the
# answer a caller gets depends on whether the extension happens to be loaded.
# An address is a single line of printable text: an embedded control character
# (a newline above all — the lever for header injection into a mail envelope)
# is not part of one, so both engines reject it wherever it appears.
EMAIL_CORPUS: list[tuple[str, bool]] = [
    ("alice@example.com", True),
    ("bob@test.org", True),
    ("has@dot.co", True),
    ("invalid", False),
    ("no-at-sign", False),
    ("@nodomain", False),
    ("trailing@.", False),
    ("a@b.co\n", False),
    ("a\n@b.co", False),
    ("a@b.co\r\n", False),
    ("a@\rb.co", False),
    ("a@b\t.co", False),
    ("a@b.co\x00", False),
    ("\x01a@b.co", False),
    ("a@b.co\x7f", False),
    # Long enough that the control character lands inside a full 16-byte SIMD
    # chunk rather than the scalar remainder.
    ("ab\ncdefghijklmnop@example.com", False),
    ("averyverylongmailbox@example.com\n", False),
    *[(text, False) for text in SURROGATE_INPUTS],
]


def test_the_one_email_engine_scores_the_whole_corpus() -> None:
    """One engine, checked against the corpus it has to get right.

    This used to compare the SIMD engine against a regex twin reached by hiding
    the native module, because there were two live implementations and either
    could be taken. There is one now, so there is nothing to compare it to and
    nothing to hide — the corpus itself is the statement of what an address is
    on this surface.
    """
    corpus = [text for text, _ in EMAIL_CORPUS]
    expected = [ok for _, ok in EMAIL_CORPUS]

    native_results = validate_emails_batch(corpus).results
    mismatches = [
        (text, want, got)
        for (text, want), got in zip(EMAIL_CORPUS, native_results, strict=True)
        if want != got
    ]
    assert not mismatches, f"SIMD engine: {mismatches}"
    assert native_results == expected
    check("the SIMD email engine scores the whole corpus as documented", True)

    # The rejection must not have left a pending exception behind.
    follow_up = validate_emails_batch(["a@b.com"])
    assert follow_up.results == [True], follow_up.results
    check("control-character rejection leaves no pending exception", True)


# ── Performance benchmarks ────────────────────────────────────────────────────


def run_benchmarks() -> None:
    print(f"\n{'=' * 60}")

    # Batch int validation
    N = 10_000
    big_ints = list(range(N))
    start = time.perf_counter()
    for _ in range(100):
        validate_ints_batch(big_ints, 0, N)
    elapsed = time.perf_counter() - start
    total = N * 100
    print(
        f"validate_ints_batch: {total:,} ints in {elapsed:.3f}s = "
        f"{total / elapsed:,.0f}/sec"
    )

    # Batch user validation
    users_1k = [
        {"name": f"User{i}", "email": f"user{i}@test.com", "age": 20 + (i % 80)}
        for i in range(1000)
    ]
    start = time.perf_counter()
    for _ in range(100):
        validate_users_batch(users_1k)
    elapsed = time.perf_counter() - start
    total = 1000 * 100
    print(
        f"validate_users_batch: {total:,} users in {elapsed:.3f}s = "
        f"{total / elapsed:,.0f}/sec"
    )

    # Batch model validation
    model_data = [
        {"name": f"User{i}", "age": 20 + (i % 80), "score": float(i)}
        for i in range(1000)
    ]
    start = time.perf_counter()
    for _ in range(100):
        validate_model_batch(model_data, User)
    elapsed = time.perf_counter() - start
    total = 1000 * 100
    print(
        f"validate_model_batch: {total:,} models in {elapsed:.3f}s = "
        f"{total / elapsed:,.0f}/sec"
    )

    # Compare: individual model creation
    start = time.perf_counter()
    for _ in range(100):
        for d in model_data:
            User(**d)
    elapsed = time.perf_counter() - start
    print(
        f"Individual User(): {total:,} models in {elapsed:.3f}s = "
        f"{total / elapsed:,.0f}/sec"
    )

    print(f"{'=' * 60}")


_TESTS = [
    test_ints_batch,
    test_strings_batch,
    test_emails_batch,
    test_users_batch,
    test_model_batch,
    test_surrogate_emails_batch,
    test_surrogate_users_batch,
    test_surrogate_strings_and_ints_batch,
    test_surrogate_model_batch,
    test_surrogate_spec_key,
    test_the_one_email_engine_scores_the_whole_corpus,
]


def main() -> bool:
    # The asserts inside each section abort the run on the first violation, as
    # before — the tally is emitted before exiting.
    for fn in _TESTS:
        try:
            fn()
        except Exception as exc:
            check(fn.__name__, False, f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
            finish()
            return False
    run_benchmarks()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
