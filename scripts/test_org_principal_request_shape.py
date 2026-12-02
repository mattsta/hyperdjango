"""The organization records a request builds read no shared cell and are built once.

What was wrong. ``OrgPrincipal`` is constructed for every key-authenticated
request and every ``current_principal`` call, yet it was a frozen dataclass
with a GENERATED constructor, which reaches ``object.__setattr__`` through a
closure cell once per field — nine reads of one cell every request thread
shares, and a shared cell does not parallelise (the probe measured 740 ns per
construction). Its ``orgs`` property built a new tuple and a new
``MembershipEntry`` on every read, so ``principal.orgs is principal.orgs`` was
False — the shape already fixed on ``SessionUser``. The records the key
middleware and the plan cache build (``_CreatorAuthority``, ``_SubSnapshot``)
and the service actor a service key's write builds had the same generated
constructors, and none of the organization classes a request reaches —
principal, resolver, policy, key middleware and its cached records, plan and
snapshot — was pinned, so every ``isinstance`` the guard's principal check
answers False walked an ordinary ``__mro__``, and every property read reached
an ordinary descriptor. None of the organization modules was on the
free-threading gates, so nothing would have said so.

The fix. Written constructors against the pinned ``object_setattr``; ``orgs``
built on first read into a slot that is excluded from comparison, hashing and
the repr; ``pin_class`` on each class; and the modules added to
``tests/test_hot_dataclass_shape.py`` and
``tests/test_request_path_classes_pinned.py``, so a regression fails by name.

What this proves. Each per-request constructor has no free variables; each
class is immortal with its MRO; a principal answers the same ``orgs`` tuple on
every read, carrying its one membership; reading ``orgs`` changes neither its
equality, its hash nor its repr; and it is still frozen.

# hyper-test: unit
"""

import dataclasses

from hyperdjango.auth.user import MembershipEntry
from hyperdjango.immortal import is_immortal
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, _CreatorAuthority, _VerifiedKey
from hyperdjango.orgs.plans import Plan, _SubSnapshot
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.principal import OrgPrincipal, ServiceActor
from hyperdjango.orgs.resolver import OrgResolver
from hyperdjango.testkit import check, finish, run_main

PER_REQUEST: tuple[type, ...] = (
    OrgPrincipal,
    ServiceActor,
    _CreatorAuthority,
    _VerifiedKey,
    _SubSnapshot,
)
PINNED: tuple[type, ...] = PER_REQUEST + (
    OrgResolver,
    OrgPolicy,
    OrgAPIKeyAuth,
    Plan,
)


def _principal() -> OrgPrincipal:
    return OrgPrincipal(
        org_id=41,
        user_id=7,
        scopes=frozenset({"orgs.read"}),
        via="api_key",
        org_roles=frozenset({"admin"}),
        org_slug="acme",
        org_name="Acme",
        org_permissions=frozenset({"organization.view"}),
        key_id=3,
    )


def test_constructors_read_no_cell() -> None:
    for cls in PER_REQUEST:
        freevars = cls.__init__.__code__.co_freevars
        check(
            f"{cls.__name__}.__init__ reads no closure cell",
            freevars == (),
            str(freevars),
        )


def test_classes_are_pinned() -> None:
    for cls in PINNED:
        check(
            f"{cls.__name__} and its MRO are immortal",
            is_immortal(cls) and is_immortal(cls.__mro__),
        )


def test_orgs_is_built_once() -> None:
    principal = _principal()
    first = principal.orgs
    check("orgs answers the same tuple on every read", first is principal.orgs)
    check(
        "carrying the one membership the principal acts under",
        first
        == (
            MembershipEntry(
                id=41,
                slug="acme",
                name="Acme",
                default=True,
                roles=frozenset({"admin"}),
            ),
        ),
        repr(first),
    )
    fresh = _principal()
    check(
        "reading orgs changes neither equality nor hash",
        principal == fresh and hash(principal) == hash(fresh),
    )
    check(
        "nor the repr",
        repr(principal) == repr(fresh) and "_orgs" not in repr(principal),
        repr(principal),
    )
    check(
        "the constructor keeps its public signature",
        [f.name for f in dataclasses.fields(OrgPrincipal) if f.init]
        == [
            "org_id",
            "user_id",
            "scopes",
            "via",
            "org_roles",
            "org_slug",
            "org_name",
            "org_permissions",
            "key_id",
            "key_table",
        ],
    )
    try:
        principal.org_id = 42
        refused = False
    except dataclasses.FrozenInstanceError:
        refused = True
    check("and the principal is still frozen", refused and principal.org_id == 41)


def test_written_constructors_keep_their_defaults() -> None:
    bare = OrgPrincipal(org_id=1, user_id=None, scopes=frozenset(), via="session")
    check(
        "an OrgPrincipal built with only its required fields has the defaults",
        bare.org_roles == frozenset()
        and bare.org_slug == ""
        and bare.org_name == ""
        and bare.org_permissions == frozenset()
        and bare.key_id is None,
        repr(bare),
    )
    actor = ServiceActor(org_id=1, key_id=2, role="svc", permissions=frozenset())
    check("a ServiceActor's key_name defaults to empty", actor.key_name == "")
    snapshot = _SubSnapshot()
    check(
        "an empty subscription snapshot has the defaults",
        snapshot.plan == ""
        and snapshot.state is None
        and snapshot.seats == 0
        and snapshot.exists is False
        and snapshot.valid_until is None,
        repr(snapshot),
    )
    authority = _CreatorAuthority(
        roles=frozenset({"a"}), permissions=frozenset({"p"}), active=True
    )
    check(
        "a creator authority holds what it was given",
        authority.roles == frozenset({"a"})
        and authority.permissions == frozenset({"p"})
        and authority.active is True,
    )


def main() -> bool:
    print("\n── Constructors ──")
    test_constructors_read_no_cell()
    print("\n── Pinned ──")
    test_classes_are_pinned()
    print("\n── orgs ──")
    test_orgs_is_built_once()
    print("\n── Defaults ──")
    test_written_constructors_keep_their_defaults()
    return finish()


if __name__ == "__main__":
    run_main(main)
