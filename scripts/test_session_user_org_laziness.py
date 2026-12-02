#!/usr/bin/env python3
"""What an authenticated request pays for an organizational layer it never has.

The organizations package is opt-in: an application that never imports it is
supposed to behave exactly as before. ``SessionUser`` broke half of that
promise. It decoded three organization keys out of the session dict inside
``__post_init__`` — on every authenticated request of every application,
installed or not — and held three materialized fields for the result.

Measured (scripts/profile_session_user.py), constructing a session user from a
plain session with no organization keys cost 2246 ns, against 321 ns for the
same class with the organization branch removed. Two thirds of that went to
``_role_set``, whose container check asks ``isinstance`` against two abstract
base classes and built a fresh ``str | bytes | Mapping`` union object on every
call — paid twice for a plain session and once more per materialized
membership, which is why a session carrying five memberships cost 14 µs to
build and one carrying fifty cost 92 µs.

The organization half of a session is now decoded on first read and cached,
and the two container decoders answer a list or a tuple by exact type before
reaching the abstract-base-class path. A plain session costs 499 ns to build,
of which 23 ns is the organizational layer; a session carrying memberships
costs the same, because nothing has asked for them yet.

This asserts the OUTCOMES that must survive that:

- a session with no organization keys answers the not-installed defaults;
- the organization keys are not read until something asks for them, and are
  read exactly once thereafter;
- what is then answered is the full decode, identical to what eager decoding
  produced, for every container shape a session store can hand back — list,
  tuple, set, frozenset — and empty for the two shapes that name no roles;
- a session user's other fields are unaffected either way.

# hyper-test: unit
"""

from dataclasses import dataclass, field

from hyperdjango.auth.user import MembershipEntry, SessionUser, membership_entries
from hyperdjango.testkit import check, finish, run_main

ORG_KEYS = ("orgs", "org_roles", "org_permissions")

PLAIN: dict[str, object] = {
    "id": 1,
    "username": "alice",
    "email": "alice@example.test",
    "groups": ["staff"],
    "permissions": ["project.change_project"],
}

ENTRY: dict[str, object] = {
    "id": 7,
    "slug": "acme",
    "name": "Acme",
    "default": True,
    "roles": ["owner", "billing"],
}


@dataclass(slots=True)
class Reads:
    """Which session keys were looked up, in order."""

    keys: list[str] = field(default_factory=list)

    def org_reads(self) -> list[str]:
        return [k for k in self.keys if k in ORG_KEYS]


class RecordingSession(dict):
    """A session dict that records every ``get`` its reader performs.

    Not a dataclass: the instrument has to BE a dict, because that is what
    ``SessionUser`` is handed and what it reads through.
    """

    def __init__(self, data: dict[str, object], reads: Reads) -> None:
        super().__init__(data)
        self.reads = reads

    def get(self, key, default=None):
        self.reads.keys.append(key)
        return super().get(key, default)


def org_session(roles: object) -> dict[str, object]:
    session = dict(PLAIN)
    session["orgs"] = [dict(ENTRY, roles=roles)]
    session["active_org_id"] = 7
    session["org_roles"] = roles
    session["org_permissions"] = ["project.change_project"]
    return session


def main() -> bool:
    print("\n── A session no organizational layer wrote ──")
    plain = SessionUser(dict(PLAIN))
    check("orgs is empty", plain.orgs == ())
    check("org_roles is an empty frozenset", plain.org_roles == frozenset())
    check("org_permissions is an empty frozenset", plain.org_permissions == frozenset())
    check("org_id is None", plain.org_id is None)
    check("in_org_role answers no", not plain.in_org_role("owner"))
    check("has_org_perm answers no", not plain.has_org_perm("change_project"))
    check("the identity surface is untouched", plain.username == "alice")
    check("and so are the platform groups", plain.groups == frozenset({"staff"}))

    print("\n── Nothing is read until something asks ──")
    reads = Reads()
    recorded = RecordingSession(dict(PLAIN), reads)
    user = SessionUser(recorded)
    check(
        "constructing a session user reads no organization key",
        reads.org_reads() == [],
        str(reads.keys),
    )
    check(
        "and it still read the platform groups, so the probe is live",
        "groups" in reads.keys,
        str(reads.keys),
    )

    reads.keys.clear()
    installed = RecordingSession(org_session(["owner"]), reads)
    user = SessionUser(installed)
    check(
        "nor does one carrying memberships",
        reads.org_reads() == [],
        str(reads.keys),
    )
    _ = user.orgs
    first = list(reads.org_reads())
    check(
        "reading orgs decodes the whole organization half, once",
        first == ["orgs", "org_roles", "org_permissions"],
        str(first),
    )
    _ = user.org_roles
    _ = user.org_permissions
    _ = user.orgs
    check(
        "and every later read is answered from that one decode",
        reads.org_reads() == first,
        str(reads.org_reads()),
    )

    print("\n── What is answered is the full decode ──")
    user = SessionUser(org_session(["owner", "billing"]))
    check("the membership is there", len(user.orgs) == 1, str(user.orgs))
    entry = user.orgs[0]
    check("with its id", entry.id == 7)
    check("its slug", entry.slug == "acme")
    check("its name", entry.name == "Acme")
    check("its default flag", entry.default is True)
    check(
        "and its roles as a frozenset",
        entry.roles == frozenset({"owner", "billing"}),
        str(entry.roles),
    )
    check("org_id is the active organization", user.org_id == 7)
    check("in_org_role matches", user.in_org_role("owner"))
    check("has_org_perm matches", user.has_org_perm("project.change_project"))
    check(
        "the tuple is the same object on every read",
        user.orgs is user.orgs,
    )

    print("\n── Every container shape gives one answer ──")
    expected = frozenset({"owner", "billing"})
    for label, roles in (
        ("list", ["owner", "billing"]),
        ("tuple", ("owner", "billing")),
        ("set", {"owner", "billing"}),
        ("frozenset", frozenset({"owner", "billing"})),
    ):
        shaped = SessionUser(org_session(roles))
        check(
            f"roles arriving as a {label} decode to the same frozenset",
            shaped.org_roles == expected and shaped.orgs[0].roles == expected,
            f"{shaped.org_roles} / {shaped.orgs[0].roles}",
        )

    print("\n── And the shapes that name no roles name none ──")
    for label, roles in (
        ("a bare string", "owner"),
        ("a mapping", {"owner": False}),
    ):
        shaped = SessionUser(org_session(roles))
        check(
            f"{label} grants nothing",
            shaped.org_roles == frozenset() and shaped.orgs[0].roles == frozenset(),
            f"{shaped.org_roles} / {shaped.orgs[0].roles}",
        )

    print("\n── The membership decoder agrees with itself ──")
    entries = membership_entries([dict(ENTRY), dict(ENTRY, id=9, slug="globex")])
    check("a list decodes every well-formed entry", len(entries) == 2, str(entries))
    check(
        "a tuple decodes the same",
        membership_entries(tuple([dict(ENTRY)])) == (entries[0],),
    )
    check(
        "entries are MembershipEntry instances",
        all(isinstance(e, MembershipEntry) for e in entries),
    )
    check("a mapping names no memberships", membership_entries({"id": 7}) == ())
    check("a bare string names none", membership_entries("acme") == ())
    check("None names none", membership_entries(None) == ())
    check(
        "an entry missing an addressing field is dropped",
        membership_entries([{"id": 7, "slug": "acme"}]) == (),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
