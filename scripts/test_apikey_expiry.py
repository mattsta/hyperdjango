"""
APIKey expiry timezone-normalization regression test (Finding N7).

# hyper-test: unit

Run: uv run hyper-test apikey_expiry

Background
----------
``SignedAPIKeyMixin.verify`` checks ``instance.expires_at`` against the
current time. The column is TIMESTAMPTZ, so what a row hands back is an aware
instant or None (never expires) — there is no text to parse and no naive value
to guess a zone for; a naive datetime is refused when it is written. (The
column used to be TEXT, and a naive ISO string raised ``TypeError`` comparing
offset-naive and offset-aware datetimes: a 500 on every verification.)

The comparison is between instants: a key whose expiry has passed is
refused, one whose expiry is ahead — in any zone — is served.

This test drives the REAL ``verify`` classmethod (via ``.__func__`` bound
to a lightweight fake ``cls``) so it exercises the exact production code
path — no DB, no network.
"""

import asyncio
import sys
from datetime import UTC, datetime, timedelta, timezone

from hyperdjango.signing import SignedAPIKeyMixin

_verify = SignedAPIKeyMixin.verify.__func__

FUTURE = datetime.now(UTC) + timedelta(days=30)
PAST = datetime.now(UTC) - timedelta(days=30)


class _FakeEngine:
    def decode_ref(self, signed):
        # Non-None => proceed to DB lookup / expiry check.
        return "reference-value"


class _FakeQuery:
    def __init__(self, instance):
        self._instance = instance

    async def first(self):
        return self._instance


class _FakeManager:
    def __init__(self, instance):
        self._instance = instance

    def filter(self, **kwargs):
        return _FakeQuery(self._instance)


class _FakeInstance:
    def __init__(self, expires_at):
        self.expires_at = expires_at
        self.is_active = True


def _make_cls(expires_at):
    """Build a minimal fake `cls` carrying everything verify() touches."""

    class _FakeAPIKey:
        _key_display_prefix = "sk_"
        objects = _FakeManager(_FakeInstance(expires_at))

        @classmethod
        def token_engine(cls) -> _FakeEngine:
            return _FakeEngine()

        # The real two phases, rebound to this fake: verify() delegates to
        # them, and the expiry rule under test lives in the second. Taking
        # the underlying functions (rather than the mixin's bound
        # classmethods) keeps them reading THIS class's prefix, engine and
        # manager, so the production code path is what runs.
        reference_hash = classmethod(SignedAPIKeyMixin.reference_hash.__func__)
        verify_reference_hash = classmethod(
            SignedAPIKeyMixin.verify_reference_hash.__func__
        )

    return _FakeAPIKey


def _verify_expires(expires_at):
    """Run the real verify() against a fake instance with this expires_at."""
    cls = _make_cls(expires_at)
    return asyncio.run(_verify(cls, "sk_anything"))


passed = 0
failed = 0
errors: list[str] = []


def check(name, condition):
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        errors.append(name)
        print(f"  FAIL  {name}")


def check_valid(name, expires_at):
    """A valid (non-expired) key must return the instance, never raise."""
    try:
        result = _verify_expires(expires_at)
    except Exception as exc:  # noqa: BLE001 -- test must surface the raise
        failed_raise(name, exc)
        return
    check(name, result is not None)


def check_rejected(name, expires_at):
    """An expired key must return None (rejected), never raise."""
    try:
        result = _verify_expires(expires_at)
    except Exception as exc:  # noqa: BLE001 -- test must surface the raise
        failed_raise(name, exc)
        return
    check(name, result is None)


def failed_raise(name, exc):
    global failed
    failed += 1
    errors.append(f"{name}: raised {type(exc).__name__}: {exc}")
    print(f"  FAIL  {name}: raised {type(exc).__name__}: {exc}")


def main() -> int:
    print("=" * 70)
    print("APIKey expiry timezone normalization (Finding N7)")
    print("=" * 70)

    # ── Aware instants, as a TIMESTAMPTZ column hands them back ─────────
    check_valid("aware-datetime future -> valid", FUTURE)
    check_rejected("aware-datetime past -> rejected", PAST)

    # ── The same instants in another zone compare as instants ───────────
    plus_nine = timezone(timedelta(hours=9))
    check_valid("future in +09:00 -> valid", FUTURE.astimezone(plus_nine))
    check_rejected("past in +09:00 -> rejected", PAST.astimezone(plus_nine))

    # ── No expiry ───────────────────────────────────────────────────────
    check_valid("None -> never expires", None)

    print()
    print("=" * 70)
    total = passed + failed
    print(f"Results: {passed}/{total} passed, {failed} failed")
    if errors:
        print("\nFailures:")
        for e in errors:
            print(f"  {e}")
    print("=" * 70)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
