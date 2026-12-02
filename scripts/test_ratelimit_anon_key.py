"""Anonymous callers get their own rate-limit budget, not a shared one.

A rate-limit key answers "whose budget does this request spend". For a signed-in
caller that is their id; for everyone else it has to be something that
distinguishes one client from another, and the only thing available is the
address.

Both key functions used to test ``request.user is None`` to mean "nobody is
signed in". That sentinel stopped being produced — ``SessionAuth`` sets
``AnonymousUser`` for an unauthenticated request, which is not None — so the
address fallback became unreachable and every anonymous caller in the process
collapsed onto the single key ``user:anon``. One client could then exhaust the
anonymous budget for every visitor, on exactly the unauthenticated paths
(sign-up, sign-in, password reset) where a shared budget is most damaging.

No existing test saw it because every rate-limit test signs in first, and an
authenticated caller was keyed correctly throughout.

Run: uv run hyper-test ratelimit_anon_key
"""

# hyper-test: unit

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.ratelimit import ip_key, org_key, user_key
from hyperdjango.testkit import check, finish, run_main


class _Request:
    """A request carrying the two typed attributes the key functions read."""

    api_principal = None

    def __init__(self, user, ip: str) -> None:
        self.user = user
        self.headers: dict[str, str] = {}
        self.path = "/signup"
        self.client_ip = ip
        self.remote_addr = ip


def _anonymous(ip: str) -> _Request:
    """An unauthenticated request in the shape auth middleware leaves it."""
    return _Request(AnonymousUser(), ip)


def _unauthenticated_bare(ip: str) -> _Request:
    """The other anonymous shape: no auth middleware ran at all."""
    return _Request(None, ip)


def _signed_in(user_id: int, ip: str) -> _Request:
    return _Request(
        SessionUser(
            {
                "user_id": user_id,
                "id": user_id,
                "username": f"u{user_id}",
                "orgs": [],
                "active_org_id": None,
                "org_roles": [],
                "org_permissions": [],
            }
        ),
        ip,
    )


def test_anonymous_callers_do_not_share_a_bucket() -> None:
    """The defect: three clients, three budgets — not one."""
    keys = {
        user_key(_anonymous(ip))
        for ip in ("203.0.113.1", "203.0.113.2", "198.51.100.7")
    }
    check(
        "three anonymous callers get three distinct keys",
        len(keys) == 3,
        f"keys={sorted(keys)} — they share a budget, so one client can "
        "exhaust it for every visitor",
    )
    check(
        "and the key is the caller's address",
        all(k.startswith("ip:") for k in keys),
        f"keys={sorted(keys)}",
    )


def test_no_anonymous_caller_keys_to_a_constant() -> None:
    """Pins the specific collapse: a constant key is the failure mode."""
    key = user_key(_anonymous("203.0.113.9"))
    check(
        "an anonymous caller never keys to a shared constant",
        key != "user:anon",
        f"key={key!r} — AnonymousUser has id None and username '', so a "
        "fallback chain ending in a literal collapses every caller onto it",
    )


def test_both_anonymous_shapes_are_treated_alike() -> None:
    """A request that met no auth middleware and one that did agree."""
    ip = "203.0.113.4"
    check(
        "AnonymousUser and a bare unauthenticated request key identically",
        user_key(_anonymous(ip))
        == user_key(_unauthenticated_bare(ip))
        == ip_key(_Request(None, ip)),
        f"anon={user_key(_anonymous(ip))!r} bare={user_key(_unauthenticated_bare(ip))!r}",
    )


def test_org_key_falls_through_to_the_same_answer() -> None:
    """The organization key shares the fallback, so it shares the fix."""
    keys = {org_key(_anonymous(ip)) for ip in ("203.0.113.1", "203.0.113.2")}
    check(
        "anonymous callers with no organization do not share an org bucket",
        len(keys) == 2 and all(k.startswith("ip:") for k in keys),
        f"keys={sorted(keys)}",
    )


def test_a_signed_in_caller_is_still_keyed_by_identity() -> None:
    """The path that always worked must keep working."""
    check(
        "a signed-in caller keys to their id",
        user_key(_signed_in(11, "203.0.113.1")) == "user:11",
    )
    check(
        "two signed-in callers from ONE address still get separate budgets",
        user_key(_signed_in(11, "203.0.113.1"))
        != user_key(_signed_in(12, "203.0.113.1")),
        "callers behind one NAT would share a budget",
    )
    check(
        "one signed-in caller from two addresses shares ONE budget",
        user_key(_signed_in(11, "203.0.113.1"))
        == user_key(_signed_in(11, "198.51.100.7")),
        "rotating address would reset the budget",
    )


def main() -> bool:
    print("\n── anonymous callers ──")
    test_anonymous_callers_do_not_share_a_bucket()
    test_no_anonymous_caller_keys_to_a_constant()
    test_both_anonymous_shapes_are_treated_alike()
    test_org_key_falls_through_to_the_same_answer()
    print("\n── and identity keying is unchanged ──")
    test_a_signed_in_caller_is_still_keyed_by_identity()
    return finish()


if __name__ == "__main__":
    run_main(main)
