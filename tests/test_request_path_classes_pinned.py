"""Validation gate: every class a request builds or type-tests is pinned.

A class costs a request four reads, and only one of them is visible in the
source. Instantiating it is visible. ``isinstance(x, C)`` is visible but its
cost is not — an answer of **False** does not take the exact-type fast path, it
walks ``type(x).__mro__``, one shared tuple, per check. The third is invisible
entirely: an attribute read that misses the instance falls through to the
class, walks the same MRO, and hands back the class dict's value. The fourth is
the descriptors — ``Model.from_record`` is reached by name once per hydrated
row, and both the ``classmethod`` wrapper and the function inside it are
ordinary objects whose reference counts every request thread shares.

On the free-threaded interpreter each of those touches a reference count every
thread shares. ``scripts/bench_per_thread_primitives_scaling.py`` prices both
halves: six ``isinstance`` checks that answer False run 0.83 M/s at 0.21x
across eight threads and 22.5 M/s at 5.41x with the row's class pinned; six
fall-through attribute reads run 0.60 M/s at 0.13x and 42.7 M/s at 5.09x. The
serializer's whole ceiling was the first of those, measured through a row whose
class nobody had pinned.

``hyperdjango.immortal.pin_class`` removes it for one call at class creation —
and, being one call at class creation, it is exactly the kind of thing a
later edit drops without breaking anything a test would otherwise notice. That
is what this gate is for. Every class below is on a request path; each must be
immortal, carry an immortal ``__mro__`` — the tuple the walk actually reads —
and reach no ordinary descriptor through that MRO, wrapper or callable inside.

**Adding a class is one line** in :data:`REQUEST_PATH_CLASSES`. Add one the
moment a request starts building or type-testing it.

Reverting the fix fails this: drop the ``pin_class`` call for any listed class
and its four rows fail, naming the module and the class; take the
``pin_descriptors`` call back out of ``pin_class`` and the descriptor rows fail
naming the first ordinary one; pin the wrapper without the function inside it
and only the last row fails.
"""

import importlib
from dataclasses import dataclass

import pytest

from hyperdjango.immortal import is_immortal

#: ``(module, class name)`` pairs that must be pinned once the module imports.
#: One line per class, grouped by the part of the request that reaches it.
REQUEST_PATH_CLASSES: tuple[tuple[str, str], ...] = (
    # The dispatch boundary: one Request per request, one CaseInsensitiveDict
    # inside it, one UploadedFile per uploaded part, one Response on the way
    # out — and Response is type-tested by the handler-result contract, which
    # is an isinstance answering False for every handler that returns something
    # else. CookiePolicy is built per session write.
    ("hyperdjango.request", "Request"),
    ("hyperdjango.request", "CaseInsensitiveDict"),
    ("hyperdjango.request", "UploadedFile"),
    ("hyperdjango.response", "Response"),
    ("hyperdjango.response", "CookiePolicy"),
    # Routing: the record the trie hands back, read on every resolve.
    ("hyperdjango.router", "Route"),
    # The ORM. A QuerySet is cloned by every filter() in a chain; a WhereNode
    # is built per condition; the deferred records are built per narrowed
    # query and type-tested per value that is NOT one, which is the isinstance
    # that walks the other value's MRO.
    ("hyperdjango.query", "QuerySet"),
    ("hyperdjango.query", "CompiledQuery"),
    ("hyperdjango.query", "DeferredColumn"),
    ("hyperdjango.query", "DeferredSpec"),
    ("hyperdjango.query", "ColumnNarrowing"),
    ("hyperdjango.query", "JoinedNode"),
    ("hyperdjango.query", "SpannedPK"),
    # Read by every query-cache hit: its prefix and tables build the key.
    ("hyperdjango.query", "ResultPlan"),
    ("hyperdjango.where", "WhereNode"),
    # Expressions. filter() and annotate() accept these positionally and ask
    # isinstance of what they were handed — several checks per call, most of
    # them answering False.
    ("hyperdjango.expressions", "Expression"),
    ("hyperdjango.expressions", "Q"),
    ("hyperdjango.expressions", "F"),
    ("hyperdjango.expressions", "Value"),
    ("hyperdjango.expressions", "Aggregate"),
    ("hyperdjango.expressions", "Count"),
    ("hyperdjango.expressions", "Subquery"),
    ("hyperdjango.expressions", "Exists"),
    ("hyperdjango.expressions", "OuterRef"),
    # Identity. A SessionUser per authenticated request, AnonymousUser for
    # every request without one, and the organization half when a session
    # carries it.
    ("hyperdjango.auth.user", "SessionUser"),
    ("hyperdjango.auth.user", "AnonymousUser"),
    ("hyperdjango.auth.user", "OrgSessionState"),
    ("hyperdjango.auth.user", "MembershipEntry"),
    # The guard chain: a spec compiled per route, a context built per guarded
    # request, a denial per refusal, and two enums read per evaluation.
    ("hyperdjango.guard.types", "GuardSpec"),
    ("hyperdjango.guard.types", "GuardRequirement"),
    ("hyperdjango.guard.types", "GuardContext"),
    ("hyperdjango.guard.types", "GuardDenial"),
    ("hyperdjango.guard.types", "RequirementKind"),
    ("hyperdjango.guard.types", "DenyReason"),
    # The handler @guard returns — every guarded request calls one — and the
    # compiled built-in requirements a chain calls on every request.
    ("hyperdjango.guard.decorator", "GuardedHandler"),
    ("hyperdjango.guard.requirements", "_AuthenticatedCheck"),
    ("hyperdjango.guard.requirements", "_StaffCheck"),
    ("hyperdjango.guard.requirements", "_GroupCheck"),
    ("hyperdjango.guard.requirements", "_PermissionCheck"),
    ("hyperdjango.guard.requirements", "_SuperuserCheck"),
    ("hyperdjango.guard.requirements", "_APIKeyCheck"),
    # Tenancy: the reference resolved once per scoped request, and the
    # QuerySet subclass every scoped query clones.
    ("hyperdjango.tenantref", "TenantRef"),
    ("hyperdjango.tenancy", "TenantQuerySet"),
    ("hyperdjango.tenantref", "TenantKind"),
    # Telemetry. NoopSpan answers every unsampled span, which at the shipped
    # one-per-cent ratio is almost every request.
    ("hyperdjango.telemetry.context", "SpanContext"),
    ("hyperdjango.telemetry.tracing", "NoopSpan"),
    ("hyperdjango.telemetry.tracing", "Span"),
    ("hyperdjango.telemetry.tracing", "_SpanCM"),
    ("hyperdjango.telemetry.tracing", "Tracer"),
    ("hyperdjango.telemetry.tracing", "ActiveTenant"),
    # Signing: the engine whose methods run on every signed cookie and every
    # API key, its per-key record, and the result of generating one.
    ("hyperdjango.signing", "TokenEngine"),
    ("hyperdjango.signing", "SigningKey"),
    ("hyperdjango.signing", "_KeyRecord"),
    ("hyperdjango.signing", "APIKeyResult"),
    # Middleware records built per request rather than per application.
    ("hyperdjango.standalone_middleware", "MiddlewareSpan"),
    ("hyperdjango.standalone_middleware", "MiddlewareTimeline"),
    ("hyperdjango.standalone_middleware", "NativeCorsAnswer"),
    # The in-process cache: every hit finds ``get`` on the backend's class and
    # reads one entry, and every write allocates an entry.
    ("hyperdjango.cache", "LocMemCache"),
    ("hyperdjango.cache", "_CacheEntry"),
    ("hyperdjango.cache", "_FrontEntry"),
    # REST: the two records a keyset page decodes per request.
    ("hyperdjango.keyset", "CursorKey"),
    ("hyperdjango.keyset", "CursorPayload"),
    # Organizations. The principal a key request (and current_principal)
    # builds and the guard type-tests; the service actor a service key's write
    # builds; the resolver TenantMiddleware calls and the policy and mode
    # enums it reads; the key middleware and the records its caches hand a
    # hit; the snapshot and plan an entitlement check reads.
    ("hyperdjango.orgs.principal", "OrgPrincipal"),
    ("hyperdjango.orgs.principal", "ServiceActor"),
    ("hyperdjango.orgs.resolver", "OrgResolver"),
    ("hyperdjango.orgs.policy", "OrgPolicy"),
    ("hyperdjango.orgs.policy", "MembershipMode"),
    ("hyperdjango.orgs.policy", "SignupMode"),
    ("hyperdjango.orgs.api_keys", "OrgAPIKeyAuth"),
    ("hyperdjango.orgs.api_keys", "_VerifiedKey"),
    ("hyperdjango.orgs.api_keys", "_CreatorAuthority"),
    # The signed-key machinery both key middlewares share: the base the hit
    # runs in, the front entry it reads and the answer a miss builds; and the
    # user-owned key middleware, its principal and its cached records.
    ("hyperdjango.auth.key_auth", "SignedKeyAuth"),
    ("hyperdjango.auth.key_auth", "FrontEntry"),
    ("hyperdjango.auth.key_auth", "Admission"),
    ("hyperdjango.auth.user_api_keys", "UserAPIKeyAuth"),
    ("hyperdjango.auth.user_api_keys", "UserKeyPrincipal"),
    ("hyperdjango.auth.user_api_keys", "_UserVerifiedKey"),
    ("hyperdjango.auth.user_api_keys", "_OwnerAuthority"),
    # A service identity's authority, the principal a call builds, the
    # record of how far its gate got, and the access log every gate writes.
    ("hyperdjango.auth.service_identity", "ServiceIdentityAuth"),
    ("hyperdjango.auth.service_identity", "ServicePrincipal"),
    ("hyperdjango.auth.service_identity", "_Resolution"),
    ("hyperdjango.auth.service_identity", "ServiceAccessLog"),
    ("hyperdjango.orgs.plans", "_SubSnapshot"),
    ("hyperdjango.orgs.plans", "Plan"),
    ("hyperdjango.orgs.plans", "Limit"),
    # The plan front: the registry an entitlement hit compares, the thread's
    # entry it reads, and the ledger a fill consults.
    ("hyperdjango.orgs.plans", "PlanRegistry"),
    ("hyperdjango.orgs.plans", "_PlanFront"),
    ("hyperdjango.orgs.plans", "_FrontLedger"),
    ("hyperdjango.orgs.guard", "_EntitlementCheck"),
    # The compiled organization guard checks: a route's requirement calls one
    # of these on every request it guards.
    ("hyperdjango.orgs.guard", "_MemberCheck"),
    ("hyperdjango.orgs.guard", "_RoleCheck"),
    ("hyperdjango.orgs.guard", "_PermissionCheck"),
    ("hyperdjango.orgs.guard", "_SessionCheck"),
    ("hyperdjango.orgs.guard", "_ScopeCheck"),
    # Channels and live queries: a Message per publish, the subscriber records
    # and channel read per delivery, the layer every publish reaches, the
    # envelope per inbound NOTIFY; a ModelChange per announced save, and the
    # LiveQuery, its model slot and subscriptions reached per publish.
    ("hyperdjango.channels", "Message"),
    ("hyperdjango.channels", "Subscription"),
    ("hyperdjango.channels", "Channel"),
    ("hyperdjango.channels", "ChannelGroup"),
    ("hyperdjango.channels", "ChannelLayer"),
    ("hyperdjango.channels", "InMemoryChannelLayer"),
    ("hyperdjango.channels", "PgChannelLayer"),
    ("hyperdjango.channels", "_Envelope"),
    ("hyperdjango.realtime", "ModelChange"),
    ("hyperdjango.realtime", "LiveQuery"),
    ("hyperdjango.realtime", "_ModelSlot"),
    ("hyperdjango.realtime", "_LiveSubscription"),
    ("hyperdjango.realtime", "LiveConnection"),
    # Pricing by time: a Window per tiling lookup, the states an accrual read
    # builds, and what a WindowedChoice.pick returns — one per offer quoted.
    ("hyperdjango.accrual", "Window"),
    ("hyperdjango.accrual", "InstrumentState"),
    ("hyperdjango.accrual", "ScheduleState"),
    ("hyperdjango.windows", "WindowMatch"),
    ("hyperdjango.windows", "NoWindow"),
    # Pricing: what every cost builds (a charge per rated dimension, its line,
    # the summary) and what it reads (a price list's card, entries, prices).
    ("hyperdjango.pricing", "Price"),
    ("hyperdjango.pricing", "RateCardEntry"),
    ("hyperdjango.pricing", "RateCard"),
    ("hyperdjango.pricing", "PriceList"),
    ("hyperdjango.pricing", "Charge"),
    ("hyperdjango.pricing", "CostLine"),
    ("hyperdjango.pricing", "CostSummary"),
    ("hyperdjango.currency", "Currency"),
)


@dataclass(frozen=True, slots=True)
class Descriptor:
    """One descriptor found in a pinned class's MRO, and what it holds."""

    owner: str
    name: str
    obj: object
    #: The callables inside the wrapper — what the reach hands back, or builds
    #: a bound method around. A property carries between one and three of them,
    #: which is why this is collected rather than assumed.
    held: tuple[object, ...]


def _descriptors(cls: type) -> list[Descriptor]:
    """Every classmethod, staticmethod and property in ``cls``'s MRO.

    The MRO, because that is where a request reads them from: a model reaches
    ``from_record`` off ``Model`` and a view reaches its configuration off a
    base, never off the leaf.
    """
    found: list[Descriptor] = []
    for klass in cls.__mro__:
        for name, value in klass.__dict__.items():
            # dynamic-attr: asking a class body what KIND of descriptor each
            # name holds IS the check; there is no static spelling of "every
            # name in this class's dictionary".
            if isinstance(value, (classmethod, staticmethod)):
                found.append(
                    Descriptor(
                        owner=klass.__qualname__,
                        name=name,
                        obj=value,
                        held=(value.__func__,),
                    )
                )
            elif isinstance(value, property):
                found.append(
                    Descriptor(
                        owner=klass.__qualname__,
                        name=name,
                        obj=value,
                        held=tuple(
                            accessor
                            for accessor in (value.fget, value.fset, value.fdel)
                            if accessor is not None
                        ),
                    )
                )
    return found


def _resolve(module_name: str, class_name: str) -> type:
    module = importlib.import_module(module_name)
    # dynamic-attr: the pair under test IS a module name and a class name read
    # from data, which is what makes adding a class one line. There is no
    # static spelling of "every entry in this list".
    return getattr(module, class_name)


@pytest.mark.parametrize(("module_name", "class_name"), REQUEST_PATH_CLASSES)
def test_class_is_pinned(module_name: str, class_name: str) -> None:
    cls = _resolve(module_name, class_name)
    assert is_immortal(cls), (
        f"{module_name}.{class_name} is not immortal. It is built or "
        f"type-tested on a request path, so instantiating it and calling a "
        f"constructor on it cost a reference count all twenty-four threads "
        f"contend for. Call hyperdjango.immortal.pin_class on it where the "
        f"class is declared, or take it off REQUEST_PATH_CLASSES if a request "
        f"no longer reaches it."
    )


@pytest.mark.parametrize(("module_name", "class_name"), REQUEST_PATH_CLASSES)
def test_class_mro_is_pinned(module_name: str, class_name: str) -> None:
    cls = _resolve(module_name, class_name)
    assert is_immortal(cls.__mro__), (
        f"{module_name}.{class_name}.__mro__ is not immortal. That tuple is "
        f"what every isinstance check answering False walks, and what every "
        f"attribute read that falls through from the instance to the class "
        f"walks. Pinning the class without its MRO leaves the expensive half "
        f"in place — hyperdjango.immortal.pin_class does both."
    )


@pytest.mark.parametrize(("module_name", "class_name"), REQUEST_PATH_CLASSES)
def test_class_descriptors_are_pinned(module_name: str, class_name: str) -> None:
    """Every classmethod, staticmethod and property in the MRO is immortal.

    A descriptor is the third read a class costs and the last one that was
    left ordinary. Reaching one by name — which is all
    ``Model.from_record`` costs before it is even called, once per hydrated
    row — runs backwards with thread count while it is.
    """
    cls = _resolve(module_name, class_name)
    ordinary = [d for d in _descriptors(cls) if not is_immortal(d.obj)]
    assert not ordinary, (
        f"{module_name}.{class_name} reaches "
        f"{len(ordinary)} ordinary descriptor(s) through its MRO, the first "
        f"being {ordinary[0].owner}.{ordinary[0].name}. A classmethod, a "
        f"staticmethod and a property are ordinary objects — the deferred "
        f"reference counting a plain function gets stops at the wrapper — so "
        f"reaching one takes a reference count every request thread contends "
        f"for. hyperdjango.immortal.pin_class pins them; something on this "
        f"class's path stopped calling it."
    )


@pytest.mark.parametrize(("module_name", "class_name"), REQUEST_PATH_CLASSES)
def test_what_the_descriptors_hold_is_pinned(module_name: str, class_name: str) -> None:
    """And so is the callable inside each one, which is the half that matters.

    Reaching a classmethod hands back a bound method built around the function
    INSIDE the wrapper, and building one takes a reference on that function; a
    staticmethod's ``__get__`` hands back the function itself. Pinning the
    wrapper and not the function leaves the read exactly where it was —
    measured at 0.26x across twenty-four threads either way.
    """
    cls = _resolve(module_name, class_name)
    ordinary = [
        (d, held) for d in _descriptors(cls) for held in d.held if not is_immortal(held)
    ]
    assert not ordinary, (
        f"{module_name}.{class_name} holds {len(ordinary)} ordinary "
        f"callable(s) inside pinned descriptors, the first being the one in "
        f"{ordinary[0][0].owner}.{ordinary[0][0].name}. The wrapper is not "
        f"the object the reach hands back: pinning it alone measures the same "
        f"0.26x as pinning nothing, and pinning the function with it measures "
        f"17.9x."
    )


def test_every_model_class_is_pinned() -> None:
    """The metaclass pins models, so a model declared anywhere is covered.

    Listing models one by one would be a list of the application's tables
    rather than of the platform's shapes. What the platform guarantees is that
    ModelMeta pins whatever it finishes, and this asserts that on a model the
    platform itself declares.
    """
    from hyperdjango.auth.user import Group, User

    for model in (User, Group):
        assert is_immortal(model), (
            f"{model.__name__} is not immortal: ModelMeta stopped pinning the "
            f"classes it finishes. Every serializer getter asks "
            f"isinstance(row, dict) of a model instance and gets False, which "
            f"walks this class's __mro__ once per field per row."
        )
        assert is_immortal(model.__mro__), (
            f"{model.__name__}.__mro__ is not immortal: see above — the MRO "
            f"tuple is the object those checks actually read."
        )


def test_every_serializer_class_is_pinned() -> None:
    """The serializer metaclasses pin what they finish, plan and all."""
    from hyperdjango.serializers import Serializer, SerializerField

    class _Probe(Serializer):
        id: int = SerializerField()

    assert is_immortal(_Probe), (
        "SerializerMeta stopped pinning the classes it finishes. Every "
        "_serialize_one call reads the plan off the class, which is an "
        "instance read that falls through and walks this MRO."
    )
    assert is_immortal(_Probe.__mro__), (
        "The serializer class's MRO is not pinned — pin_class does both, so "
        "this says the call was replaced by a bare immortal()."
    )
    ordinary = [
        d
        for d in _descriptors(_Probe)
        if not is_immortal(d.obj) or not all(is_immortal(h) for h in d.held)
    ]
    assert not ordinary, (
        f"a serializer class finished by SerializerMeta reaches "
        f"{len(ordinary)} ordinary descriptor(s), the first being "
        f"{ordinary[0].owner}.{ordinary[0].name}. `data`, `to_internal_value` "
        f"and the compiled flat encoder are all reached off the class per "
        f"call; pin_serializer_class goes through pin_class, which pins them."
    )


def test_the_list_is_not_empty() -> None:
    """A gate over an empty list passes without asserting anything."""
    assert REQUEST_PATH_CLASSES, (
        "REQUEST_PATH_CLASSES is empty, so this file asserts nothing. Every "
        "class a request builds or type-tests belongs in it."
    )


def test_an_unpinned_class_is_detected() -> None:
    """The reader distinguishes; it does not answer True for every class.

    Without this, a broken ``is_immortal`` answering True for anything would
    make every row above pass while asserting nothing. A class built here has
    never been pinned, so both halves must read False.
    """

    class _Ordinary:
        pass

    assert is_immortal(_Ordinary) is False
    assert is_immortal(_Ordinary.__mro__) is False
