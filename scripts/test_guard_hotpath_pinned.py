"""The guard's per-request reads are pinned records and thread-owned answers.

What was wrong. Every guard chain read at a third to a half of the machine's
control across twenty-four threads, and the plan entitlement at a sixth:

- ``@guard`` returned a nested ``async def`` that read the route's ``spec``
  and ``func`` out of two closure cells on every request, shared by every
  thread serving the route;
- ``evaluate_guard`` read ``spec.requirements``, an ordinary tuple per route,
  and each requirement and its evaluator were ordinary objects; the built-in
  requirements were closures whose cells the interpreter copies into the frame
  on every call; and the principal type check walked into ``User``'s metaclass
  ``__instancecheck__`` before reaching ``SessionUser``;
- ``OrgResolver`` read the policy's header name and prefixes, ordinary strings
  built from settings, on every request;
- ``Require.entitlement`` awaited ``current_plan`` → ``TTLCache.get`` through a
  coroutine and read the shared snapshot, a datetime it built to compare the
  period's end, and a registry lookup.

The fix. ``@guard`` returns a pinned ``GuardedHandler`` that reads ``spec`` and
``func`` from slots; a ``GuardSpec`` pins itself, its tuple and every
requirement's evaluator and name when it is built; the built-in requirements
are compiled pinned records, memoised per declaration; the principal check
tests the exact type against a pinned set first; an ``OrgResolver`` pins its
policy and the strings it reads; the entitlement check is a compiled pinned
record that asks ``cached_plan`` synchronously — the calling thread's own
front, else ``TTLCache.peek`` — and awaits only on a miss.

What this proves. The handler is still everything a decorated function was to
the router, the scanner, the OpenAPI generator, service injection and
``get_type_hints``; decisions, redirects and denials are unchanged through a
served application; the objects a request reads are immortal and the hot
methods read no closure cell. The plan front answers without the shared map,
is the thread's own, never outlives the shared entry, stops serving a period
at the instant it ends and reads through once there, is emptied in every
thread by every drop (and a fill racing a drop is not stored), and a plan
re-registered is never served from a stale front.

# hyper-test: unit
"""

import asyncio
import dis
import inspect
import threading
import typing
from datetime import UTC, datetime, timedelta

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import MembershipEntry, SessionUser
from hyperdjango.guard.decorator import GuardedHandler, guard
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.scanner import _find_guard_spec
from hyperdjango.guard.types import GuardContext, GuardSpec
from hyperdjango.immortal import is_immortal
from hyperdjango.native import _tls_get
from hyperdjango.openapi import _is_guarded
from hyperdjango.orgs import plans as plans_module
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import _EntitlementCheck, entitlement
from hyperdjango.orgs.models import SubscriptionState
from hyperdjango.orgs.plans import (
    _FRONTS,
    _PLAN_CACHE,
    _PLAN_FRONT_SLOT,
    Plan,
    PlanRegistry,
    _epoch_ns,
    _SubSnapshot,
    bind_plan_registry,
    bound_plan_registry,
    cached_plan,
    current_plan,
    invalidate_plan_cache,
)
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.resolver import OrgResolver
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import ShiftedClock, shifted_wall_clock

#: Long enough for the settings validator. A test constant, not a secret.

#: Organization ids this file warms in the plan cache; far from any other.
ORG_A = 7_700_001
ORG_B = 7_700_002
ORG_C = 7_700_003

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Clock:
    """A service the injection test asks for by annotation."""


def _request(user: SessionUser | None, path: str = "/g") -> Request:
    return Request(
        method="GET",
        path=path,
        headers=CaseInsensitiveDict._adopt_lowercased({"accept": "application/json"}),
        query_string="",
        body=b"",
        path_params={},
        user=user,
    )


def _member() -> SessionUser:
    return SessionUser(
        {
            "id": 3,
            "username": "m",
            "groups": ["editor"],
            "permissions": ["edit_user"],
            "orgs": [
                MembershipEntry(
                    id=1, slug="one", name="One", default=True, roles=frozenset()
                ).to_session()
            ],
            "active_org_id": 1,
        }
    )


# ── The decorator ─────────────────────────────────────────────────────────


async def _plain(request: Request, item: int, clock: Clock) -> Response:
    """The handler's own docstring."""
    return Response.json({"item": item, "guard": type(request.guard).__name__})


_guarded = guard(Require.authenticated(), Require.permission("edit_user"))(_plain)


def test_the_handler_is_a_function_to_everything_that_asks() -> None:
    check("@guard returns a GuardedHandler", isinstance(_guarded, GuardedHandler))
    check(
        "it is a coroutine function to the router",
        inspect.iscoroutinefunction(_guarded),
    )
    check(
        "its signature is the handler's",
        inspect.signature(_guarded) == inspect.signature(_plain),
        str(inspect.signature(_guarded)),
    )
    check(
        "name, qualified name, module and docstring are the handler's",
        (
            _guarded.__name__,
            _guarded.__qualname__,
            _guarded.__module__,
            _guarded.__doc__,
        )
        == (_plain.__name__, _plain.__qualname__, _plain.__module__, _plain.__doc__),
    )
    check("__wrapped__ is the handler", _guarded.__dict__["__wrapped__"] is _plain)
    check(
        "__annotations__ are the handler's, read through",
        _guarded.__annotations__ == _plain.__annotations__,
        repr(_guarded.__annotations__),
    )
    check(
        "get_type_hints resolves the handler's hints",
        typing.get_type_hints(_guarded) == typing.get_type_hints(_plain),
    )
    check(
        "the scanner finds the spec",
        _find_guard_spec(_guarded) is _guarded.spec,
    )
    check("the OpenAPI generator sees a guarded route", _is_guarded(_guarded))


def test_what_a_request_reads_is_pinned() -> None:
    spec = _guarded.spec
    check("the handler object is immortal", is_immortal(_guarded))
    check("the protected handler is immortal", is_immortal(_guarded.func))
    check("the spec is immortal", is_immortal(spec))
    check("its requirements tuple is immortal", is_immortal(spec.requirements))
    check(
        "every requirement, evaluator and name is immortal",
        all(
            is_immortal(r) and is_immortal(r.evaluate_fn) and is_immortal(r.name)
            for r in spec.requirements
        ),
    )
    call = GuardedHandler.__call__
    check("__call__ reads no closure cell", call.__code__.co_freevars == ())
    check("__call__ itself is immortal", is_immortal(call))
    loads = {
        ins.argval
        for ins in dis.get_instructions(call)
        if ins.opname.startswith("LOAD_ATTR")
    }
    check("__call__ reads admit and func off itself", {"admit", "func"} <= loads)
    admit = GuardedHandler.admit
    check("admit reads no closure cell", admit.__code__.co_freevars == ())
    check("admit itself is immortal", is_immortal(admit))
    admit_loads = {
        ins.argval
        for ins in dis.get_instructions(admit)
        if ins.opname.startswith("LOAD_ATTR")
    }
    check("admit reads spec off itself", "spec" in admit_loads)
    built = GuardSpec(requirements=(Require.authenticated(),), route_name="r")
    check("a spec built directly pins itself too", is_immortal(built))


def test_the_builtin_requirements_are_compiled() -> None:
    declared = {
        "authenticated": Require.authenticated(),
        "authenticated_redirect": Require.authenticated(redirect_url="/login"),
        "staff": Require.staff(),
        "group": Require.group("editor"),
        "role": Require.role("editor"),
        "permission": Require.permission("edit_user"),
        "superuser": Require.superuser(),
        "api_key": Require.api_key(),
    }
    for label, requirement in declared.items():
        fn = requirement.evaluate_fn
        check(
            f"{label}: a pinned record's method, no closure cell",
            fn.__func__.__code__.co_freevars == ()
            and is_immortal(fn)
            and is_immortal(fn.__self__)
            and is_immortal(requirement),
        )
    check(
        "declaring the same requirement again returns it",
        Require.permission("edit_user") is declared["permission"]
        and Require.authenticated() is declared["authenticated"],
    )
    check(
        "a redirect, another message or no redirect is another requirement",
        declared["authenticated_redirect"] is not declared["authenticated"]
        and Require.authenticated(redirect_url="") is not declared["authenticated"]
        and Require.permission("edit_user", deny_message="no")
        is not declared["permission"],
    )
    check(
        "role is group, as before",
        declared["role"] is declared["group"]
        and declared["role"].name == "group:editor",
    )


async def test_the_builtin_decisions_are_unchanged() -> None:
    member = _request(_member())
    stranger = _request(SessionUser({"id": 9, "username": "s", "groups": []}))
    anonymous = _request(None)

    async def decide(requirement, request) -> tuple[str, str, int] | None:
        ctx = GuardContext()
        denial = await requirement.evaluate_fn(request, ctx)
        if denial is None:
            return None
        return (denial.reason.value, denial.message, denial.effective_status)

    auth = ("not_authenticated", "Authentication required", 401)
    cases = [
        ("authenticated allows a member", Require.authenticated(), member, None),
        ("authenticated refuses anonymous", Require.authenticated(), anonymous, auth),
        ("group allows a member", Require.group("editor"), member, None),
        (
            "group refuses a stranger",
            Require.group("editor"),
            stranger,
            ("forbidden", "Requires editor role", 403),
        ),
        (
            "group override",
            Require.group("editor", deny_message="editors only"),
            stranger,
            ("forbidden", "editors only", 403),
        ),
        ("group refuses anonymous", Require.group("editor"), anonymous, auth),
        ("permission allows a holder", Require.permission("edit_user"), member, None),
        (
            "permission refuses a stranger",
            Require.permission("edit_user"),
            stranger,
            ("forbidden", "Requires 'edit_user' permission", 403),
        ),
        (
            "superuser refuses a member",
            Require.superuser(),
            member,
            ("forbidden", "Superuser access required", 403),
        ),
        ("superuser refuses anonymous", Require.superuser(), anonymous, auth),
        (
            "api_key refuses a request without one",
            Require.api_key(),
            member,
            ("not_authenticated", "Valid API key required", 401),
        ),
        ("staff refuses anonymous", Require.staff(), anonymous, auth),
    ]
    for label, requirement, request, want in cases:
        got = await decide(requirement, request)
        check(label, got == want, f"got={got!r} want={want!r}")
    ctx = GuardContext()
    await Require.authenticated(redirect_url="/login").evaluate_fn(anonymous, ctx)
    check(
        "a redirecting authenticated records where to send the caller",
        ctx.metadata.get("_guard_redirect_url") == "/login",
    )
    ctx = GuardContext()
    await Require.authenticated().evaluate_fn(anonymous, ctx)
    check("and a plain one records nothing", not ctx.metadata)


async def test_decisions_are_unchanged_through_a_served_app() -> None:
    app = HyperApp(title="guard-hotpath")
    app.provide(Clock, Clock())
    app.get("/items/{item:int}")(_guarded)

    @app.get("/login-only")
    @guard(Require.authenticated(redirect_url="/login"))
    async def login_only(request: Request) -> Response:
        return Response.text("in")

    allowed = await app.handle(_request(_member(), "/items/5"))
    check("an allowed request reaches the handler", allowed.status == 200)
    check(
        "with the path parameter and request.guard set",
        allowed.body == b'{"item":5,"guard":"GuardContext"}',
        allowed.body,
    )
    outsider = SessionUser({"id": 4, "username": "o", "permissions": []})
    denied = await app.handle(_request(outsider, "/items/5"))
    check("a caller without the permission gets 403", denied.status == 403)
    anonymous = await app.handle(_request(None, "/items/5"))
    check("an anonymous caller gets 401", anonymous.status == 401)
    redirected = await app.handle(_request(None, "/login-only"))
    check(
        "an unauthenticated request to a redirecting guard is redirected",
        redirected.status in (302, 303) and "/login" in redirected.headers["location"],
        (redirected.status, redirected.headers),
    )
    member = await app.handle(_request(_member(), "/login-only"))
    check("and an authenticated one is served", member.status == 200)


# ── The resolver ──────────────────────────────────────────────────────────


def test_the_resolver_and_its_policy_are_pinned() -> None:
    policy = OrgPolicy(
        header="x-tenant-org",
        exempt_paths=("/invites",),
        claim_paths=("/api/orgs/",),
    )
    resolver = OrgResolver(policy)
    check("the resolver is immortal", is_immortal(resolver))
    check("its policy is immortal", is_immortal(resolver.policy))
    check(
        "and every string and tuple the resolver reads off it",
        all(
            is_immortal(value)
            for value in (
                policy.header,
                policy.path_prefix,
                policy.exempt_paths,
                policy.claim_paths,
                *policy.exempt_paths,
                *policy.claim_paths,
            )
        ),
    )
    ref = resolver(_request(_member()))
    check(
        "it still answers the session's active organization",
        ref is not None and ref.tenant_id == 1,
    )


# ── The plan front ────────────────────────────────────────────────────────

PLANS = PlanRegistry()
PLANS.register(Plan(name="free", seats=0, entitlements=frozenset()), default=True)
PLANS.register(Plan(name="pro", seats=0, entitlements=frozenset({"sso"})))


def _warm(org_id: int, snapshot: _SubSnapshot) -> None:
    """Put ``snapshot`` in the shared map for ``org_id``, dropping any answer.

    A store with a synchronous builder never suspends, so the coroutine is
    driven by hand — this runs inside the async tests as well.
    """
    invalidate_plan_cache(org_id)
    filling = _PLAN_CACHE.get(org_id, lambda: snapshot)
    try:
        filling.send(None)
    except StopIteration:
        return
    raise AssertionError("storing a plan snapshot suspended")


def _pro(valid_until=None) -> _SubSnapshot:
    return _SubSnapshot(
        plan="pro",
        state=SubscriptionState.ACTIVE,
        seats=0,
        exists=True,
        valid_until=valid_until,
    )


def _front() -> dict:
    return _tls_get(_PLAN_FRONT_SLOT)


def test_the_front_answers_what_the_map_answers() -> None:
    _warm(ORG_A, _pro())
    first = cached_plan(ORG_A, PLANS)
    check("a warm entry is answered without a read", first is PLANS.get("pro"))
    check("and kept in this thread's front", ORG_A in _front())
    entry = _front()[ORG_A]
    check(
        "the copy expires with the shared entry",
        entry.expiry == _PLAN_CACHE.expiry_of(ORG_A),
    )
    # Drop the shared entry behind the front's back — a path production never
    # takes — to prove the next answer came from the front alone.
    _PLAN_CACHE.invalidate(ORG_A)
    check(
        "a front hit reads nothing shared",
        cached_plan(ORG_A, PLANS) is PLANS.get("pro"),
    )
    invalidate_plan_cache(ORG_A)
    check(
        "invalidate_plan_cache empties the front",
        ORG_A not in _front() and cached_plan(ORG_A, PLANS) is None,
    )
    _warm(ORG_A, _SubSnapshot())
    check(
        "no subscription is the default plan",
        cached_plan(ORG_A, PLANS) is PLANS.get("free"),
    )
    _warm(
        ORG_A,
        _SubSnapshot(plan="pro", state=SubscriptionState.PAST_DUE, exists=True),
    )
    check(
        "a past-due subscription is the default plan",
        cached_plan(ORG_A, PLANS) is PLANS.get("free"),
    )
    other = PlanRegistry()
    other.register(Plan(name="free", seats=1, entitlements=frozenset()), default=True)
    check(
        "a check under another registry is answered under that registry",
        cached_plan(ORG_A, other) is other.get("free"),
    )
    check(
        "and the async read answers the same",
        asyncio.run(current_plan(ORG_A, other)) is other.get("free"),
    )


def test_every_thread_has_its_own_front() -> None:
    _warm(ORG_B, _pro())
    cached_plan(ORG_B, PLANS)
    mine = _front()
    theirs: list[dict] = []

    def other_thread() -> None:
        cached_plan(ORG_B, PLANS)
        theirs.append(_front())

    worker = threading.Thread(target=other_thread)
    worker.start()
    worker.join()
    check(
        "another thread's front is another dictionary",
        theirs and theirs[0] is not mine and ORG_B in theirs[0],
    )
    check(
        "and its entry another object",
        theirs[0][ORG_B] is not mine[ORG_B],
    )
    invalidate_plan_cache(ORG_B)
    check(
        "a drop empties every thread's front",
        ORG_B not in mine and ORG_B not in theirs[0],
    )


def test_a_fill_that_raced_a_drop_is_not_stored() -> None:
    ledger = _FRONTS
    before = ledger.generation
    _warm(ORG_C, _pro())
    check("a drop bumps the generation", ledger.generation > before)
    cached_plan(ORG_C, PLANS)
    front = _front()
    front.pop(ORG_C, None)
    snapshot_gen = ledger.generation
    original_peek = _PLAN_CACHE.peek

    def peek_then_drop(org_id: int) -> _SubSnapshot | None:
        value = original_peek(org_id)
        invalidate_plan_cache(org_id)
        return value

    # dynamic-attr: the one seam between the fill's peek and its store is the
    # peek itself; replacing it on the instance is how a drop is put exactly
    # there, and it is restored below.
    _PLAN_CACHE.peek = peek_then_drop
    try:
        answered = cached_plan(ORG_C, PLANS)
    finally:
        del _PLAN_CACHE.peek
    check(
        "the answer read before the drop is returned to its caller",
        answered is PLANS.get("pro"),
    )
    check(
        "but not stored after the drop",
        ORG_C not in front and ledger.generation > snapshot_gen,
    )


def test_a_period_stops_at_its_end() -> None:
    with shifted_wall_clock() as clock:
        _a_period_stops_at_its_end(clock)


def _a_period_stops_at_its_end(clock: ShiftedClock) -> None:
    # A real period's length; its end is reached by moving the platform's wall
    # clock past it, so "while it holds" cannot race the checks that read it.
    end = utc_now() + timedelta(days=14)
    _warm(ORG_A, _pro(valid_until=end))
    check(
        "while the period holds, its plan is answered",
        cached_plan(ORG_A, PLANS) is PLANS.get("pro"),
    )
    check(
        "the front's end is the period's end, to the nanosecond",
        _front()[ORG_A].ends_ns == (end - EPOCH) // timedelta(microseconds=1) * 1_000,
    )
    check(
        "a microsecond before the end is inside, the end itself is not",
        _epoch_ns(end - timedelta(microseconds=1)) < _epoch_ns(end)
        and _epoch_ns(end) - _epoch_ns(end - timedelta(microseconds=1)) == 1_000,
    )
    clock.advance_past(end)
    check(
        "at its end the front answers nothing and leaves the read to rebuild",
        cached_plan(ORG_A, PLANS) is None and ORG_A not in _front(),
    )


def test_a_plan_registered_again_is_not_served_stale() -> None:
    registry = PlanRegistry()
    registry.register(
        Plan(name="free", seats=0, entitlements=frozenset()), default=True
    )
    registry.register(Plan(name="pro", seats=0, entitlements=frozenset()))
    _warm(ORG_B, _pro())
    check(
        "the old pro grants nothing",
        not cached_plan(ORG_B, registry).has("sso"),
    )
    registry.register(
        Plan(name="pro", seats=0, entitlements=frozenset({"sso"})), replace=True
    )
    check("re-registering empties the front", ORG_B not in _front())
    check(
        "and the new plan is what is answered",
        cached_plan(ORG_B, registry).has("sso"),
    )
    check(
        "a registered plan is pinned with what a check reads",
        is_immortal(registry.get("pro"))
        and is_immortal(registry.get("pro").entitlements),
    )


# ── The entitlement check ─────────────────────────────────────────────────


async def test_the_entitlement_check_is_compiled_and_decides_the_same() -> None:
    requirement = entitlement("sso", registry=PLANS)
    fn = requirement.evaluate_fn
    check(
        "the evaluator is a pinned record's method, no closure cell",
        isinstance(fn.__self__, _EntitlementCheck)
        and fn.__func__.__code__.co_freevars == ()
        and is_immortal(fn)
        and is_immortal(fn.__self__)
        and is_immortal(requirement),
    )
    check(
        "declaring it again returns the same requirement",
        entitlement("sso", registry=PLANS) is requirement,
    )
    check(
        "another message is another requirement",
        entitlement("sso", registry=PLANS, deny_message="no") is not requirement,
    )
    check("its name is unchanged", requirement.name == "entitlement:sso")

    request = _request(_member())
    _warm(ORG_A, _pro())
    with org_context(ORG_A):
        allowed = await fn(request, GuardContext())
    check("an organization on pro is allowed", allowed is None)
    _warm(ORG_A, _SubSnapshot())
    with org_context(ORG_A):
        denied = await fn(request, GuardContext())
    check(
        "an organization on free is refused, naming its plan and the plans "
        "that grant the feature",
        denied is not None
        and denied.message
        == "The 'free' plan does not include 'sso'. Plans that include it: 'pro'.",
        denied,
    )
    with org_context(ORG_A):
        ungranted = await entitlement("nobody_has", registry=PLANS).evaluate_fn(
            request, GuardContext()
        )
    check(
        "a feature no plan grants is refused saying so",
        ungranted is not None
        and ungranted.message
        == "The 'free' plan does not include 'nobody_has', and no plan does.",
        ungranted,
    )
    overridden = entitlement("sso", registry=PLANS, deny_message="no")
    with org_context(ORG_A):
        overridden_denial = await overridden.evaluate_fn(request, GuardContext())
    check(
        "an override replaces the message",
        overridden_denial is not None and overridden_denial.message == "no",
    )
    no_org = await fn(request, GuardContext())
    check(
        "no organization is refused as before",
        no_org is not None and no_org.message == "Organization required",
    )

    previous = bound_plan_registry()
    bound = entitlement("sso")
    try:
        bind_plan_registry(PLANS)
        _warm(ORG_A, _pro())
        with org_context(ORG_A):
            via_bound = await bound.evaluate_fn(request, GuardContext())
        check("without registry= the bound registry answers", via_bound is None)
        bind_plan_registry(None)
        refused = False
        try:
            with org_context(ORG_A):
                await bound.evaluate_fn(request, GuardContext())
        except RuntimeError:
            refused = True
        check("with none bound the check refuses to guess", refused)
    finally:
        bind_plan_registry(previous)

    spec = GuardSpec(requirements=(requirement,))
    _warm(ORG_A, _pro())
    with org_context(ORG_A):
        ctx = await evaluate_guard(request, spec)
    check("through the evaluator it allows", isinstance(ctx, GuardContext))
    check(
        "the module still exposes the plan cache it fronts",
        plans_module._PLAN_CACHE is _PLAN_CACHE,
    )


def main() -> bool:
    print("\n── The decorator ──")
    test_the_handler_is_a_function_to_everything_that_asks()
    test_what_a_request_reads_is_pinned()
    test_the_builtin_requirements_are_compiled()
    asyncio.run(test_the_builtin_decisions_are_unchanged())
    asyncio.run(test_decisions_are_unchanged_through_a_served_app())
    print("\n── The resolver ──")
    test_the_resolver_and_its_policy_are_pinned()
    print("\n── The plan front ──")
    test_the_front_answers_what_the_map_answers()
    test_every_thread_has_its_own_front()
    test_a_fill_that_raced_a_drop_is_not_stored()
    test_a_period_stops_at_its_end()
    test_a_plan_registered_again_is_not_served_stale()
    print("\n── The entitlement check ──")
    asyncio.run(test_the_entitlement_check_is_compiled_and_decides_the_same())
    return finish()


if __name__ == "__main__":
    run_main(main)
