"""What the organization rows share: a session, a request, and warm caches.

The organization layer's request path reads four things a workload has to
build before it can drive it: the session payload the materializer wrote at
login, the ``SessionUser`` that decodes it, a ``Request`` carrying that user
and the headers a claim travels in, and — for the two rows that read through a
cache — an entry already in that cache, because a miss is a database read and
these rows measure the hit.

Every value here is built per call from per-thread copies (``own_str``), so a
thread's session, user and request are its own, as a request's are. What stays
shared is what production shares: the resolver, the guard specs, the plan
registry and cache, the key middleware and its maps.

Priming the two caches reaches past the public surface — ``_PLAN_CACHE`` and
``_SubSnapshot`` in ``orgs/plans.py``, and the middleware's three maps and
``_VerifiedKey`` in ``orgs/api_keys.py`` — because the public way to fill them
is a database round trip, which is exactly what a hit is defined by not
making. Each of those reaches is in one function below and nowhere else, so a
change to the layer's internals breaks here, by name, not somewhere in a row.
"""

from itertools import count

from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine, own_str
from hyperdjango.auth.user import MembershipEntry, SessionUser
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, _CreatorAuthority, _VerifiedKey
from hyperdjango.orgs.models import SubscriptionState
from hyperdjango.orgs.plans import _PLAN_CACHE, Plan, PlanRegistry, _SubSnapshot
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.types import SessionData

#: The roles every membership in these sessions grants, and the permission the
#: active organization's materialized set carries. Literals, so immortal.
ORG_ROLES: tuple[str, ...] = ("admin", "member")
ORG_PERMISSION = "organization.view"

#: The user every session belongs to, and the one an API key was created by.
USER_ID = 7

#: The feature the entitlement row checks, and the plan that grants it.
ENTITLED_FEATURE = "sso"


def session_payload(memberships: int, active: int = 1) -> SessionData:
    """The session dict the organization materializer writes at login.

    ``memberships`` entries, organization ids 1..N with slugs ``org-<id>``, the
    ``active`` one marked default and carrying the materialized permissions.
    Every string is this call's own object.
    """
    orgs = [
        MembershipEntry(
            id=org_id,
            slug=own_str(f"org-{org_id}"),
            name=own_str(f"Organization {org_id}"),
            default=org_id == active,
            roles=frozenset(ORG_ROLES),
        ).to_session()
        for org_id in range(1, memberships + 1)
    ]
    return {
        "id": USER_ID,
        "username": own_str("bench-user"),
        "groups": [],
        "permissions": [],
        "orgs": orgs,
        "orgs_total": memberships,
        "active_org_id": active,
        "org_roles": [own_str(role) for role in ORG_ROLES],
        "org_permissions": [own_str(ORG_PERMISSION), own_str("view")],
    }


def session_user(memberships: int, active: int = 1) -> SessionUser:
    """A decoded session user, as ``SessionAuth`` hands one to a request."""
    return SessionUser(session_payload(memberships, active))


def org_request(
    user: SessionUser | None, headers: dict[str, str] | None = None
) -> Request:
    """A request built the way the dispatch boundary builds one, carrying ``user``."""
    lowered = {own_str(k): own_str(v) for k, v in (headers or {}).items()}
    return Request(
        method=own_str("GET"),
        path=own_str("/api/projects"),
        headers=CaseInsensitiveDict._adopt_lowercased(lowered),
        query_string="",
        body=b"",
        path_params={},
        user=user,
    )


# ── The plan cache ───────────────────────────────────────────────────────────

#: A registry with a free default and a plan that grants the feature.
PLANS = PlanRegistry()
PLANS.register(Plan(name="free", seats=0, entitlements=frozenset()), default=True)
PLANS.register(Plan(name="pro", seats=0, entitlements=frozenset({ENTITLED_FEATURE})))

#: Organization ids handed out to warm plan-cache entries. The cache's TTL is a
#: module constant (thirty seconds) and a row's measurement is longer than that,
#: so each point takes a FRESH organization and warms its entry: an entry that
#: expired inside a measured window would send the hit path to the database.
#: Starts well above the session rows' ids so the two never meet.
_PLAN_ORG_IDS = count(1_000_000)


def warm_plan_entry() -> int:
    """A new organization id with a live ``pro`` snapshot in the plan cache.

    A miss on a fresh id calls the builder given here, which stores the
    snapshot the database would have produced; nothing is invalidated, so a
    thread already hitting another entry is never sent to the database.
    """
    org_id = next(_PLAN_ORG_IDS)
    warm_plan_for(org_id)
    return org_id


def warm_plan_for(org_id: int) -> None:
    """Give ``org_id`` a live ``pro`` snapshot in the plan cache.

    For a caller that needs the entry on a SPECIFIC organization — one a
    session is a member of — and measures for less than the cache's TTL.
    """
    snapshot = _SubSnapshot(
        plan="pro", state=SubscriptionState.ACTIVE, seats=0, exists=True
    )
    drive_ready_coroutine(_PLAN_CACHE.get(org_id, lambda: snapshot))


# ── The API-key middleware's maps ────────────────────────────────────────────


def warm_api_key(
    middleware: OrgAPIKeyAuth, raw_key: str, reference_hash: str, org_id: int
) -> None:
    """Put ``raw_key`` in all three of the middleware's maps, as a verified key.

    What a first request with the key would leave behind: the raw string
    mapped to its reference hash, the hash mapped to what the key authorizes,
    and the creating user's roles in the organization. ``last_touch`` is
    infinite so the per-minute ``last_used_at`` write never comes due inside a
    measurement — that write is a database round trip, not the hit.
    """
    verified = _VerifiedKey(
        key_id=org_id,
        org_id=org_id,
        user_id=USER_ID,
        scopes=frozenset({"*"}),
        expires_at=None,
        org_is_active=True,
        org_slug=own_str(f"org-{org_id}"),
        org_name=own_str(f"Organization {org_id}"),
        last_touch=float("inf"),
    )
    # The creating member as the middleware caches them: their roles, the
    # permissions those roles grant here, and that they are still ACTIVE.
    roles = _CreatorAuthority(
        roles=frozenset(ORG_ROLES),
        permissions=frozenset({"organization.view", "membership.add"}),
        active=True,
    )
    drive_ready_coroutine(middleware._raw_hashes.get(raw_key, lambda: reference_hash))
    drive_ready_coroutine(middleware._verified.get(reference_hash, lambda: verified))
    drive_ready_coroutine(middleware._roles.get((USER_ID, org_id), lambda: roles))
