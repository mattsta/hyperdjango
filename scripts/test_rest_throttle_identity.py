#!/usr/bin/env python3
# hyper-test: unit
"""Every REST throttle counts against a caller, not against a shared constant.

What was wrong: all six REST throttles asked ``request.user is None`` to mean
"nobody is signed in". That stopped being true when the platform unified the
anonymous caller onto ``AnonymousUser()`` — a real object, never None. From
then on, with any auth middleware installed:

- ``AnonRateThrottle`` and ``DatabaseAnonThrottle`` skipped anonymous callers
  entirely, because they read as signed in — the anonymous throttle throttled
  nobody;
- ``UserRateThrottle``, ``ScopedRateThrottle`` and their database counterparts
  keyed every anonymous visitor to ``throttle:user:unknown``, one bucket that
  any single client could exhaust for all of them.

The same collapse then caught an authenticated caller with no numeric id — an
API-key principal owned by an organization rather than by a member — which fell
into ``unknown`` alongside the anonymous crowd.

Why it mattered: the throttle that exists to bound unauthenticated traffic did
not apply to it, and the throttle that exists to bound one caller was a shared
budget. Both failures are invisible until someone is denied service by a
stranger's traffic.

What this proves, over the shapes a request actually arrives in:

- an ``AnonymousUser`` is throttled by address, by every throttle, and the
  anonymous throttles do not skip it;
- two anonymous callers from different addresses get different keys;
- a signed-in user is keyed by id, and two users never share a key;
- an organization-owned API-key principal, which has no user id, is keyed by
  its own principal rather than by a constant, and two such principals from
  different organizations do not share a bucket;
- the anonymous throttles stand down for an authenticated caller, whichever
  kind.

Reverting any throttle to ``request.user is None`` collapses the anonymous
cases here onto one key and fails this file.

Usage:
    uv run hyper-test rest_throttle_identity
"""

import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango.auth.user import AnonymousUser, SessionUser  # noqa: E402
from hyperdjango.orgs import OrgPrincipal  # noqa: E402
from hyperdjango.rest import (  # noqa: E402
    AnonRateThrottle,
    DatabaseAnonThrottle,
    DatabaseScopedThrottle,
    DatabaseUserThrottle,
    ScopedRateThrottle,
    UserRateThrottle,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402


@dataclass(slots=True)
class FakeRequest:
    """What a throttle reads off a request."""

    user: object
    client_ip: str = "10.0.0.9"
    headers: dict[str, str] = field(default_factory=dict)


class FakeView:
    """A ViewSet with a throttle scope, as the scoped throttles expect."""

    throttle_scope = "reports"


ANON_THROTTLES = (AnonRateThrottle, DatabaseAnonThrottle)
IDENTITY_THROTTLES = (
    UserRateThrottle,
    ScopedRateThrottle,
    DatabaseUserThrottle,
    DatabaseScopedThrottle,
)

KEY_PRINCIPAL_A = OrgPrincipal(
    org_id=3, user_id=None, scopes=frozenset({"read"}), via="api_key"
)
KEY_PRINCIPAL_B = OrgPrincipal(
    org_id=9, user_id=None, scopes=frozenset({"read"}), via="api_key"
)


def key_for(throttle_cls, user: object, ip: str = "10.0.0.9") -> str | None:
    return throttle_cls().get_cache_key(
        FakeRequest(user=user, client_ip=ip), FakeView()
    )


def main() -> bool:
    print("=" * 64)
    print("REST throttle identity")
    print("=" * 64)

    # ── The anonymous throttles actually see anonymous callers ──────────────
    for cls in ANON_THROTTLES:
        name = cls.__name__
        anon_key = key_for(cls, AnonymousUser())
        check(
            f"{name} throttles an AnonymousUser",
            anon_key is not None and "10.0.0.9" in anon_key,
            str(anon_key),
        )
        check(
            f"{name} throttles a request with no user at all",
            key_for(cls, None) == anon_key,
            str(key_for(cls, None)),
        )
        other = key_for(cls, AnonymousUser(), ip="10.0.0.10")
        check(
            f"{name} separates two anonymous callers by address",
            other != anon_key,
            f"{anon_key} vs {other}",
        )
        check(
            f"{name} stands down for a signed-in user",
            key_for(cls, SessionUser(_data={"id": 1, "username": "a"})) is None,
        )
        check(
            f"{name} stands down for an API-key principal",
            key_for(cls, KEY_PRINCIPAL_A) is None,
        )

    # ── The identity throttles key each caller separately ───────────────────
    for cls in IDENTITY_THROTTLES:
        name = cls.__name__
        anon_key = key_for(cls, AnonymousUser())
        check(
            f"{name} keys an anonymous caller by address",
            anon_key is not None and "10.0.0.9" in anon_key,
            str(anon_key),
        )
        check(
            f"{name} does not collapse anonymous callers onto one bucket",
            key_for(cls, AnonymousUser(), ip="10.0.0.10") != anon_key,
            str(anon_key),
        )

        one = key_for(cls, SessionUser(_data={"id": 1, "username": "a"}))
        two = key_for(cls, SessionUser(_data={"id": 2, "username": "b"}))
        check(
            f"{name} keys a signed-in user by id",
            one is not None and "1" in one,
            str(one),
        )
        check(f"{name} gives two users two buckets", one != two, f"{one} vs {two}")
        check(
            f"{name} does not put a signed-in user in the anonymous bucket",
            one != anon_key,
            f"{one} vs {anon_key}",
        )

        key_a = key_for(cls, KEY_PRINCIPAL_A)
        key_b = key_for(cls, KEY_PRINCIPAL_B)
        check(
            f"{name} keys an organization-owned key principal by itself",
            key_a is not None and "unknown" not in key_a,
            str(key_a),
        )
        check(
            f"{name} gives two organizations' keys two buckets",
            key_a != key_b,
            f"{key_a} vs {key_b}",
        )
        check(
            f"{name} does not put a key principal in the anonymous bucket",
            key_a != anon_key,
            f"{key_a} vs {anon_key}",
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
