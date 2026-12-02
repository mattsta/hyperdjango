#!/usr/bin/env python3
"""What a session user costs to construct, and what a claim costs to resolve.

Two measurements the organizations layer makes claims about:

1. **"Zero cost when not installed."** ``SessionUser.__post_init__`` decodes
   the organization keys on every authenticated request whether or not any
   application installed organizations. The claim is that an application that
   never touches the package pays nothing; this measures what it actually
   pays, by timing construction from a session dict with no organization keys
   in it and comparing against the same dict's non-organization decode work.

2. **Claim resolution against membership count.** The tenant resolver has to
   turn a selection header or URL segment into one of the caller's
   memberships. That lookup must not scale with how many organizations the
   caller belongs to — a user in fifty organizations must not pay ten times
   what a user in five pays to name the one they are in.

Every workload runs for at least MIN_RUN_SECONDS, is repeated MULTI_RUN times,
and reports the median with the spread, so a run is comparable against another
run on the same machine.

Usage:
    uv run python scripts/profile_session_user.py
"""

import statistics
import time
from dataclasses import dataclass, field

from hyperdjango.auth.user import SessionUser, _role_set
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.request import Request

MIN_RUN_SECONDS = 0.5
MULTI_RUN = 9

PLAIN_SESSION: dict[str, object] = {
    "id": 1,
    "username": "alice",
    "email": "alice@example.test",
    "groups": ["staff"],
    "permissions": ["project.change_project", "change_project"],
    "is_staff": True,
    "is_superuser": False,
}


def org_session(count: int) -> dict[str, object]:
    """A session carrying ``count`` memberships, the last one active."""
    entries = [
        {
            "id": 100 + i,
            "slug": f"org-{i}",
            "name": f"Org {i}",
            "default": i == 0,
            "roles": ["member"],
        }
        for i in range(count)
    ]
    session = dict(PLAIN_SESSION)
    session["orgs"] = entries
    session["orgs_total"] = count
    session["active_org_id"] = entries[0]["id"]
    session["org_roles"] = ["member"]
    session["org_permissions"] = ["project.change_project", "change_project"]
    return session


@dataclass(slots=True)
class ControlUser:
    """SessionUser with the organization decode removed, and nothing else.

    The control for "zero cost when not installed": it does exactly what the
    shipped class does for a session that carries no organization keys, minus
    the organization branch. The difference between the two is what an
    application that never installs the layer pays per authenticated request.
    """

    _data: dict[str, object]
    groups: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        raw_groups = self._data.get("groups")
        if raw_groups:
            self.groups = _role_set(raw_groups)
        raw_perms = self._data.get("permissions")
        if raw_perms:
            self.permissions = _role_set(raw_perms)


@dataclass(slots=True)
class Timing:
    """One workload's per-operation cost, over MULTI_RUN repetitions."""

    name: str
    nanos: list[float] = field(default_factory=list)

    @property
    def median(self) -> float:
        return statistics.median(self.nanos)

    @property
    def spread(self) -> float:
        lo, hi = min(self.nanos), max(self.nanos)
        return 0.0 if self.median == 0 else (hi - lo) / self.median * 100.0

    def line(self) -> str:
        return f"  {self.name:<52} {self.median:9.1f} ns  ±{self.spread:4.2f}%"


def measure(name: str, fn, setup_iters: int = 2000) -> Timing:
    """Time ``fn`` per call: calibrate, then MULTI_RUN runs of >= MIN_RUN_SECONDS."""
    start = time.perf_counter()
    for _ in range(setup_iters):
        fn()
    per_call = (time.perf_counter() - start) / setup_iters
    iters = max(setup_iters, int(MIN_RUN_SECONDS / max(per_call, 1e-9)))

    timing = Timing(name)
    for _ in range(MULTI_RUN):
        begin = time.perf_counter_ns()
        for _ in range(iters):
            fn()
        timing.nanos.append((time.perf_counter_ns() - begin) / iters)
    return timing


def claim_request(user: SessionUser, slug: str) -> Request:
    request = Request(method="GET", path="/x", headers={"x-org-id": slug})
    request.user = user
    request.api_principal = None
    return request


def main() -> None:
    print("=" * 72)
    print("SessionUser construction and organization claim resolution")
    print("=" * 72)

    small = org_session(5)
    large = org_session(50)
    first_slug = "org-0"
    last_slug = "org-49"
    last_id = str(org_session(50)["orgs"][-1]["id"])

    print("\n── Construction ──")
    shipped = measure(
        "plain session (organizations NOT installed)",
        lambda: SessionUser(PLAIN_SESSION),
    )
    control = measure(
        "  control: the same class without the organization decode",
        lambda: ControlUser(PLAIN_SESSION),
    )
    print(shipped.line())
    print(control.line())
    delta = shipped.median - control.median
    print(
        f"  {'-> what an uninstalled layer costs per request':<52} "
        f"{delta:9.1f} ns  ({delta / control.median * 100:+.2f}%)"
    )
    for timing in (
        measure("organization session, 5 memberships", lambda: SessionUser(small)),
        measure("organization session, 50 memberships", lambda: SessionUser(large)),
    ):
        print(timing.line())

    print("\n── Claim resolution ──")
    resolve = make_org_resolver(OrgPolicy())
    small_user = SessionUser(small)
    large_user = SessionUser(large)
    reqs = {
        "5 memberships, claim by slug": claim_request(small_user, "org-4"),
        "50 memberships, first slug": claim_request(large_user, first_slug),
        "50 memberships, last slug": claim_request(large_user, last_slug),
        "50 memberships, last by id": claim_request(large_user, last_id),
    }
    for label, request in reqs.items():
        print(measure(f"resolve ({label})", lambda r=request: resolve(r)).line())

    print("\n── Cold construction + one claim (per-request shape) ──")
    for label, session, claim in (
        ("5 memberships, last slug", small, "org-4"),
        ("50 memberships, last slug", large, last_slug),
    ):
        print(
            measure(
                f"construct + resolve ({label})",
                lambda s=session, c=claim: resolve(claim_request(SessionUser(s), c)),
            ).line()
        )


if __name__ == "__main__":
    main()
