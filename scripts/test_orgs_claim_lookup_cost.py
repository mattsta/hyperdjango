#!/usr/bin/env python3
"""Resolving an organization claim costs the same at fifty memberships as at one.

Every request that names an organization — a selection header, or the segment
of a ``/o/{slug}/...`` URL — has to turn that name into one of the caller's
memberships. The resolver did it by walking the materialized membership list:
first every entry comparing slugs, then, if no slug matched and the claim was
all digits, every entry again comparing ids. A claim naming the caller's last
organization by id therefore compared against every membership twice, and the
cost of naming an organization grew with how many the caller belonged to.

The membership set is now indexed when it is decoded: one dictionary holding
every membership under both the forms a request can name it in, its slug and
its id. ``user.find_org(claim)`` is a lookup in that dictionary.

Counting comparisons rather than seconds, so the result is the same on any
machine: the slugs and ids in these sessions count every equality test made
against them. A dictionary lookup tests the one key that hashed to the same
slot; a walk tests every entry.

# hyper-test: unit
"""

from dataclasses import dataclass, field

from hyperdjango.auth.user import SessionUser
from hyperdjango.testkit import check, finish, run_main

#: A dictionary lookup may compare more than once only on a hash collision,
#: which for these key sets is not expected at all; two leaves room for one.
CONSTANT_COMPARISONS = 2


@dataclass(slots=True)
class Counter:
    """How many equality tests the keys in one session were asked to make."""

    slug: int = 0
    org_id: int = 0
    history: list[str] = field(default_factory=list)

    def reset(self) -> None:
        self.slug = 0
        self.org_id = 0


class CountingSlug(str):
    """A slug that records every equality test made against it.

    Not a dataclass: the instrument has to BE a ``str``, because that is what
    the membership decoder accepts and what a dictionary hashes.
    """

    counter: Counter

    def __new__(cls, value: str, counter: Counter) -> CountingSlug:
        made = super().__new__(cls, value)
        made.counter = counter
        return made

    def __eq__(self, other: object) -> bool:
        self.counter.slug += 1
        return str.__eq__(self, other)

    def __hash__(self) -> int:
        return str.__hash__(self)


class CountingId(int):
    """An organization id that records every equality test made against it."""

    counter: Counter

    def __new__(cls, value: int, counter: Counter) -> CountingId:
        made = super().__new__(cls, value)
        made.counter = counter
        return made

    def __eq__(self, other: object) -> bool:
        self.counter.org_id += 1
        return int.__eq__(self, other)

    def __hash__(self) -> int:
        return int.__hash__(self)


def counting_session(count: int) -> tuple[SessionUser, Counter]:
    """A session carrying ``count`` memberships whose names count comparisons."""
    counter = Counter()
    entries = [
        {
            "id": CountingId(100 + i, counter),
            "slug": CountingSlug(f"org-{i}", counter),
            "name": f"Org {i}",
            "default": i == 0,
            "roles": ["member"],
        }
        for i in range(count)
    ]
    session: dict[str, object] = {
        "id": 1,
        "username": "alice",
        "groups": [],
        "permissions": [],
        "orgs": entries,
        "orgs_total": count,
        "active_org_id": 100,
        "org_roles": ["member"],
        "org_permissions": [],
    }
    user = SessionUser(session)
    # Decode now, so the count measures the lookup and not the decode.
    _ = user.orgs
    counter.reset()
    return user, counter


def main() -> bool:
    print("\n── The claim reaches the right membership ──")
    user, counter = counting_session(50)
    last = user.find_org("org-49")
    check("a claim by slug finds its membership", last is not None and last.id == 149)
    check(
        "a claim by id finds the same one",
        user.find_org("149") is not None and user.find_org("149").id == 149,
    )
    check("the first membership is found too", user.find_org("org-0").id == 100)
    check("a claim on a non-membership finds nothing", user.find_org("initech") is None)
    check(
        "and so does one by an id the caller does not hold",
        user.find_org("9999") is None,
    )
    check(
        "a hostile non-ASCII digit claim is refused, not an error",
        user.find_org("²") is None,
    )

    print("\n── And costs the same however many memberships there are ──")
    small, small_counter = counting_session(5)
    small.find_org("org-4")
    small_slug = small_counter.slug
    check(
        f"a slug claim against 5 memberships compares at most {CONSTANT_COMPARISONS} times",
        small_slug <= CONSTANT_COMPARISONS,
        f"{small_slug} comparison(s)",
    )

    large, large_counter = counting_session(50)
    large.find_org("org-49")
    large_slug = large_counter.slug
    check(
        f"and against 50 it still compares at most {CONSTANT_COMPARISONS} times",
        large_slug <= CONSTANT_COMPARISONS,
        f"{large_slug} comparison(s)",
    )
    check(
        "so ten times the memberships is not ten times the work",
        large_slug <= small_slug,
        f"5 memberships={small_slug} 50 memberships={large_slug}",
    )

    large_counter.reset()
    large.find_org("149")
    check(
        f"a claim by id — the shape that used to walk the list twice — compares "
        f"at most {CONSTANT_COMPARISONS} times",
        large_counter.org_id <= CONSTANT_COMPARISONS,
        f"{large_counter.org_id} id comparison(s), {large_counter.slug} slug",
    )

    large_counter.reset()
    large.find_org("no-such-org")
    check(
        "and a claim that matches nothing does not walk anything either",
        large_counter.slug <= CONSTANT_COMPARISONS
        and large_counter.org_id <= CONSTANT_COMPARISONS,
        f"slug={large_counter.slug} id={large_counter.org_id}",
    )

    print("\n── A session with no organizations answers None ──")
    plain = SessionUser({"id": 1, "username": "alice"})
    check("find_org on a plain session finds nothing", plain.find_org("acme") is None)
    check("including a numeric claim", plain.find_org("7") is None)
    return finish()


if __name__ == "__main__":
    run_main(main)
