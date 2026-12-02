"""
Regression tests for auth security hardening fixes.

Tests:
1. Timing attack prevention (dummy hash on missing user)
2. Session cookie secure flag (configurable)
3. Password reset HMAC uses full hash (not truncated)
4. Session parameterized INTERVAL (already tested in test_platform_security.py)

Usage:
    uv run hyper-test auth_security
"""

# hyper-test: db_isolated

import asyncio
import contextlib
import inspect
import sys
import traceback
from unittest.mock import patch

from hyperdjango.database import Database, set_db
from hyperdjango.testkit import isolated_database_url, override_setting

# ---------------------------------------------------------------------------
# Test infrastructure
# ---------------------------------------------------------------------------

RESULTS = {"passed": 0, "failed": 0, "errors": []}
DB_URL = isolated_database_url()


def test(name):
    def decorator(func):
        async def wrapper():
            try:
                if inspect.iscoroutinefunction(func):
                    await func()
                else:
                    func()
                RESULTS["passed"] += 1
                print(f"  \u2713 {name}")
            except Exception as e:
                RESULTS["failed"] += 1
                RESULTS["errors"].append((name, traceback.format_exc()))
                print(f"  \u2717 {name}: {e}")

        wrapper.__name__ = name
        wrapper._is_test = True
        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# Timing attack prevention
# ---------------------------------------------------------------------------


@test("authenticate: a missing user verifies a password exactly as a wrong one does")
async def test_timing_attack_prevention():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    from hyperdjango.auth import permissions as permissions_module
    from hyperdjango.auth.passwords import hash_password, verify_password
    from hyperdjango.auth.permissions import _DUMMY_HASH, PermissionChecker
    from hyperdjango.auth.user import ensure_rbac_tables

    await ensure_rbac_tables(db)

    # Create a test user
    pw_hash = hash_password("correct-password")
    with contextlib.suppress(Exception):
        await db.execute(
            "INSERT INTO hyper_users (username, email, password_hash, is_active, is_staff) "
            "VALUES ($1, $2, $3, $4, $5)",
            "timing_test_user",
            "timing@test.com",
            pw_hash,
            True,
            False,
        )

    checker = PermissionChecker(db)

    # The claim is structural: exactly ONE password verification runs on
    # every refusal path, against a hash of the same cost — so the time a
    # refusal takes cannot say whether the account exists. Counted, not
    # clocked: two timings on a loaded host race each other.
    with patch.object(
        permissions_module, "verify_password", wraps=verify_password
    ) as verifications:
        result1 = await checker.authenticate("timing_test_user", "wrong-password")
        wrong_password_verifies = verifications.call_count
        verifications.reset_mock()
        result2 = await checker.authenticate("nonexistent_user_xyz", "any-password")
        missing_user_verifies = verifications.call_count

    assert result1 is None
    assert result2 is None
    assert wrong_password_verifies == 1 and missing_user_verifies == 1, (
        f"verifications: wrong password {wrong_password_verifies}, "
        f"missing user {missing_user_verifies} — each refusal must verify once"
    )
    # The dummy hash costs what a user's hash costs: the same argon2 variant
    # and parameters (everything before the salt).
    assert _DUMMY_HASH.rsplit("$", 2)[0] == pw_hash.rsplit("$", 2)[0], (
        f"dummy {_DUMMY_HASH.rsplit('$', 2)[0]} vs user {pw_hash.rsplit('$', 2)[0]}"
    )

    await db.execute("DELETE FROM hyper_users WHERE username = 'timing_test_user'")
    await db.disconnect()


# ---------------------------------------------------------------------------
# Session cookie secure flag
# ---------------------------------------------------------------------------


@test("SessionAuth: the session cookie is Secure by default")
def test_session_secure_default():
    from hyperdjango.auth.sessions import SessionAuth

    sa = SessionAuth(secret="test")
    assert sa._cookie_policy().secure is True


@test("SessionAuth: there is no per-instance Secure override")
def test_session_secure_no_constructor_override():
    from hyperdjango.auth.sessions import SessionAuth

    # SESSION_COOKIE_SECURE is the one authority; a constructor argument that
    # could contradict it is not accepted.
    try:
        SessionAuth(secret="test", secure_cookie=False)
    except TypeError as exc:
        assert "secure_cookie" in str(exc)
    else:
        raise AssertionError("secure_cookie= was accepted")


@test("SessionAuth: login sets the Secure flag from SESSION_COOKIE_SECURE")
def test_session_login_secure_flag():
    from hyperdjango.auth.sessions import InMemorySessionStore, SessionAuth
    from hyperdjango.response import Response

    store = InMemorySessionStore(max_age=3600)

    with override_setting("SESSION_COOKIE_SECURE", True):
        sa_secure = SessionAuth(secret="test-secret", store=store)
        resp1 = Response.html("<h1>OK</h1>")
        sa_secure.login(resp1, {"id": 1, "username": "test"})
        cookie1 = resp1.headers.get("set-cookie", "")
    assert "Secure" in cookie1, f"Missing Secure flag in cookie: {cookie1}"

    with override_setting("SESSION_COOKIE_SECURE", False):
        sa_insecure = SessionAuth(secret="test-secret", store=store)
        resp2 = Response.html("<h1>OK</h1>")
        sa_insecure.login(resp2, {"id": 2, "username": "test2"})
        cookie2 = resp2.headers.get("set-cookie", "")
    assert "Secure" not in cookie2, f"Unexpected Secure flag in cookie: {cookie2}"


# ---------------------------------------------------------------------------
# Password reset HMAC full hash
# ---------------------------------------------------------------------------


@test("password reset: token uses full SHA-256 (64 hex chars)")
def test_password_reset_full_hash():
    from hyperdjango.auth.password_reset import PasswordResetTokenGenerator

    class FakeUser:
        id = 1
        password_hash = "fake_hash"
        last_login = None

    gen = PasswordResetTokenGenerator(secret_key="test-secret")
    token = gen.make_token(FakeUser())

    # Token format: {timestamp}-{signature}
    parts = token.split("-", 1)
    assert len(parts) == 2
    timestamp_str, signature = parts

    # Full SHA-256 hex = 64 chars (not truncated to 32)
    assert len(signature) == 64, (
        f"HMAC truncated: got {len(signature)} chars, expected 64"
    )

    # Verify token works
    assert gen.check_token(FakeUser(), token) is True


@test("password reset: old truncated tokens rejected")
def test_password_reset_truncated_rejected():
    from hyperdjango.auth.password_reset import PasswordResetTokenGenerator

    class FakeUser:
        id = 1
        password_hash = "fake_hash"
        last_login = None

    gen = PasswordResetTokenGenerator(secret_key="test-secret")
    token = gen.make_token(FakeUser())

    # Truncate the signature to 32 chars (old format)
    parts = token.split("-", 1)
    truncated = f"{parts[0]}-{parts[1][:32]}"

    # Truncated token should be rejected
    assert gen.check_token(FakeUser(), truncated) is False


# ---------------------------------------------------------------------------
# Dummy hash constant
# ---------------------------------------------------------------------------


@test("permissions: _DUMMY_HASH is pre-computed and valid argon2")
def test_dummy_hash_exists():
    from hyperdjango.auth.permissions import _DUMMY_HASH

    assert _DUMMY_HASH is not None
    assert isinstance(_DUMMY_HASH, str)
    assert _DUMMY_HASH.startswith("$argon2")


# ---------------------------------------------------------------------------
# Run all tests
# ---------------------------------------------------------------------------


async def main():
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]

    print(f"\nAuth Security Regression Tests ({len(tests)} tests)")
    print("=" * 60)

    for t in tests:
        await t()

    print(f"\n{'=' * 60}")
    print(f"Results: {RESULTS['passed']} passed, {RESULTS['failed']} failed")

    if RESULTS["errors"]:
        print("\nFailures:")
        for name, tb in RESULTS["errors"]:
            print(f"\n--- {name} ---")
            print(tb)

    return 0 if RESULTS["failed"] == 0 else 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
