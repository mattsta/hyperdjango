"""
Every descriptor a request reaches off a pinned class is immortal, wrapper and callable.

# hyper-test: unit

Run: uv run hyper-test descriptor_pins

What was wrong
--------------
``hyperdjango.immortal.pin_class`` pins a class, its MRO and the
process-lifetime constants in its body, and it was applied at fifty-odd module
sites, in the model metaclass, in both serializer metaclasses and in every
registered view's MRO. It did not pin the class's DESCRIPTORS. A separate
helper did, and that helper was called from two places.

Everywhere else, reaching a ``classmethod``, a ``staticmethod`` or a
``property`` by name stayed the one shape this interpreter cannot parallelise.
The wrapper around a function is an ordinary object — the deferred reference
counting a plain function gets does not reach it — so the reference the lookup
takes on it is a write to one cache line from every request thread. The
hydration audit measured the production instance of that: reaching
``Model.from_record``, without even calling it, at 0.45x across the machine,
once per hydrated row of every result set.

The second half was worse, and it is why applying the helper more widely would
not have been enough on its own. Reaching a classmethod hands back a bound
method built around the function INSIDE the wrapper, and building one takes a
reference on that function; a staticmethod's ``__get__`` hands back the
function itself. So pinning the wrapper alone moved nothing — measured at 0.26x
across twenty-four threads either way — while pinning the wrapper and the
function together measured 17.9x, and at one thread was faster as well.

What this proves
----------------
Outcomes a caller can observe:

* Every classmethod, staticmethod and property reachable through the MRO of
  every class the platform pins at module level answers ``is_immortal``, and so
  does the callable inside each one (a property's ``fget``/``fset``/``fdel``).
* The same for a serializer class — both metaclasses — including one created
  long after import, because pinning is a property of class creation and not of
  import order.
* Reaching ``Model.from_record`` by name on twenty-four threads at once hands
  every thread a bound method over the same immortal function and the same
  class, with no read losing the race and no object swapped underneath it.
* A ``functools.cached_property`` is NOT pinned. It is a class attribute like
  the others, but what a reader of that name gets back is a value stored on the
  INSTANCE, computed per object — on a per-request object, a per-request value.
  Pinning here would pin the descriptor and not the thing being read.
* The reader distinguishes: a class nobody pinned reaches ordinary descriptors,
  so the checks above are not passing on an ``is_immortal`` that answers True
  for everything.

Reverting the fix fails this: take the ``pin_descriptors`` call back out of
``pin_class`` and every module-level and serializer check fails, naming the
first ordinary descriptor; pin the wrapper without the callable inside it and
the "holds" checks fail while the wrapper checks keep passing, which is the
distinction the second half of the fix is about.

Measured peak RSS: 151 MB (one interpreter, 24 threads reaching one name).
"""

import threading
from dataclasses import dataclass
from functools import cached_property

from hyperdjango.auth.user import (
    AnonymousUser,
    MembershipEntry,
    OrgSessionState,
    SessionUser,
)
from hyperdjango.expressions import (
    Aggregate,
    Avg,
    Case,
    Cast,
    Coalesce,
    CombinedExpression,
    Count,
    Exists,
    Expression,
    F,
    Max,
    Min,
    NegatedExpression,
    NotExists,
    OuterRef,
    Q,
    StdDev,
    Subquery,
    Sum,
    Value,
    Variance,
    When,
)
from hyperdjango.guard.types import (
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardRequirement,
    GuardSpec,
    RequirementKind,
)
from hyperdjango.immortal import is_immortal, pin_class
from hyperdjango.keyset import CursorKey, CursorPayload
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.profiling import RequestProfile
from hyperdjango.query import (
    ColumnNarrowing,
    CompiledQuery,
    DeferredColumn,
    DeferredSpec,
    JoinedNode,
    QuerySet,
    SpannedPK,
)
from hyperdjango.query_cache import (
    CacheStats,
    DependencyTracker,
    LocalTableVersions,
    QueryCacheManager,
    SharedTableVersions,
    VersionSnapshot,
)
from hyperdjango.request import CaseInsensitiveDict, Request, UploadedFile
from hyperdjango.response import CookiePolicy, Response
from hyperdjango.rest import (
    APIViewDispatch,
    ModelSerializer,
    ViewSetDispatch,
)
from hyperdjango.router import Route
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.signing import APIKeyResult, SigningKey, TokenEngine, _KeyRecord
from hyperdjango.standalone_middleware import (
    MiddlewareSpan,
    MiddlewareTimeline,
    NativeCorsAnswer,
    _BytesAccumulator,
)
from hyperdjango.telemetry.context import SpanContext
from hyperdjango.telemetry.tracing import ActiveTenant, NoopSpan, Span, Tracer, _SpanCM
from hyperdjango.templating import TemplateEngine
from hyperdjango.tenancy import TenantQuerySet, TenantRef
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import ViewDispatch
from hyperdjango.where import WhereNode

#: Every class the platform pins at module level, in the order the modules pin
#: them. This list is the point of the file: ``pin_class`` is one call at class
#: creation, and a call at class creation is exactly the kind of thing an edit
#: drops without breaking anything else a test would notice.
PINNED_MODULE_CLASSES: tuple[type, ...] = (
    SigningKey,
    _KeyRecord,
    TokenEngine,
    APIKeyResult,
    QuerySet,
    CompiledQuery,
    DeferredColumn,
    DeferredSpec,
    ColumnNarrowing,
    JoinedNode,
    SpannedPK,
    QueryCacheManager,
    CacheStats,
    DependencyTracker,
    VersionSnapshot,
    LocalTableVersions,
    SharedTableVersions,
    MiddlewareSpan,
    MiddlewareTimeline,
    NativeCorsAnswer,
    _BytesAccumulator,
    Expression,
    F,
    Value,
    CombinedExpression,
    NegatedExpression,
    Aggregate,
    Count,
    Sum,
    Avg,
    Max,
    Min,
    StdDev,
    Variance,
    Coalesce,
    Cast,
    Case,
    When,
    Subquery,
    OuterRef,
    Exists,
    NotExists,
    Q,
    SessionUser,
    AnonymousUser,
    OrgSessionState,
    MembershipEntry,
    NoopSpan,
    _SpanCM,
    Span,
    Tracer,
    ActiveTenant,
    SpanContext,
    RequirementKind,
    DenyReason,
    GuardDenial,
    GuardRequirement,
    GuardSpec,
    GuardContext,
    Request,
    UploadedFile,
    CaseInsensitiveDict,
    Response,
    CookiePolicy,
    Route,
    TemplateEngine,
    WhereNode,
    TenantRef,
    TenantQuerySet,
    RequestProfile,
    CursorKey,
    CursorPayload,
    ViewSetDispatch,
    APIViewDispatch,
    ViewDispatch,
)

THREADS = 24
REACHES_PER_THREAD = 2_000


@dataclass(frozen=True, slots=True)
class Reached:
    """One descriptor found in a class's MRO, and what it holds."""

    owner: str
    name: str
    obj: object
    #: The callables inside the wrapper: what the reach hands back, or builds a
    #: bound method around. One for a classmethod or a staticmethod, one to
    #: three for a property, which is why it is collected rather than assumed.
    held: tuple[object, ...]


def descriptors(cls: type) -> list[Reached]:
    """Every classmethod, staticmethod and property in ``cls``'s MRO."""
    found: list[Reached] = []
    for klass in cls.__mro__:
        for name, value in klass.__dict__.items():
            # dynamic-attr: asking a class body what KIND of descriptor each
            # name holds IS the subject of this file. There is no static
            # spelling of "every name in this class's dictionary".
            if isinstance(value, (classmethod, staticmethod)):
                found.append(
                    Reached(klass.__qualname__, name, value, (value.__func__,))
                )
            elif isinstance(value, property):
                held = tuple(
                    accessor
                    for accessor in (value.fget, value.fset, value.fdel)
                    if accessor is not None
                )
                found.append(Reached(klass.__qualname__, name, value, held))
    return found


def ordinary_wrappers(cls: type) -> list[str]:
    return [f"{d.owner}.{d.name}" for d in descriptors(cls) if not is_immortal(d.obj)]


def ordinary_callables(cls: type) -> list[str]:
    return [
        f"{d.owner}.{d.name}"
        for d in descriptors(cls)
        if not all(is_immortal(held) for held in d.held)
    ]


class Probe(TimestampMixin, Model):
    """A model, so the reached name below is the production one."""

    class Meta:
        table = "test_descriptor_pins_probe"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=40)


class ProbeSerializer(Serializer):
    """A plain serializer, finished by ``SerializerMeta``."""

    id: int = SerializerField()
    title: str = SerializerField()


class ProbeModelSerializer(ModelSerializer):
    """A model serializer, finished by the SECOND metaclass."""

    class Meta:
        model = Probe
        fields = ("id", "title")


class Unpinned:
    """A class nobody pinned — the control for every check above."""

    @classmethod
    def build(cls, value: int) -> int:
        return value

    @staticmethod
    def stat(value: int) -> int:
        return value

    @property
    def thing(self) -> int:
        return 1


class Cached:
    """A class whose expensive attribute is computed once PER INSTANCE."""

    def __init__(self, value: int) -> None:
        self.value = value

    @cached_property
    def doubled(self) -> list[int]:
        return [self.value, self.value]


pin_class(Cached)


def test_module_level_pinned_classes_carry_pinned_descriptors() -> None:
    """Every classmethod, staticmethod and property in the MRO is immortal."""
    bad = {
        cls.__qualname__: ordinary_wrappers(cls)
        for cls in PINNED_MODULE_CLASSES
        if ordinary_wrappers(cls)
    }
    check(
        "every module-level pinned class reaches only pinned descriptors",
        not bad,
        f"{len(bad)} class(es) reach an ordinary descriptor: {sorted(bad)[:4]}",
    )
    total = sum(len(descriptors(cls)) for cls in PINNED_MODULE_CLASSES)
    check(
        "the walk found descriptors to check",
        total > 100,
        f"only {total} descriptors across {len(PINNED_MODULE_CLASSES)} classes — "
        f"a walk that finds nothing asserts nothing",
    )


def test_what_those_descriptors_hold_is_pinned() -> None:
    """And the callable inside each one, which is the half that matters."""
    bad = {
        cls.__qualname__: ordinary_callables(cls)
        for cls in PINNED_MODULE_CLASSES
        if ordinary_callables(cls)
    }
    check(
        "every pinned descriptor holds a pinned callable",
        not bad,
        f"{len(bad)} class(es) hold an ordinary callable: {sorted(bad)[:4]}",
    )


def test_serializer_classes_are_covered() -> None:
    """Both metaclasses, and the bases a serialize call reads through."""
    for cls in (Serializer, ModelSerializer, ProbeSerializer, ProbeModelSerializer):
        check(
            f"{cls.__qualname__} reaches only pinned descriptors",
            not ordinary_wrappers(cls),
            f"ordinary: {ordinary_wrappers(cls)[:4]}",
        )
        check(
            f"{cls.__qualname__} holds only pinned callables",
            not ordinary_callables(cls),
            f"ordinary: {ordinary_callables(cls)[:4]}",
        )


def test_a_class_created_after_import_is_pinned_too() -> None:
    """Pinning is a property of class creation, not of import order."""

    class LateSerializer(Serializer):
        id: int = SerializerField()

    check(
        "a serializer class created now reaches only pinned descriptors",
        not ordinary_wrappers(LateSerializer),
        f"ordinary: {ordinary_wrappers(LateSerializer)[:4]}",
    )
    check(
        "and holds only pinned callables",
        not ordinary_callables(LateSerializer),
        f"ordinary: {ordinary_callables(LateSerializer)[:4]}",
    )
    check(
        "its own body's descriptors are reached through the MRO",
        len(descriptors(LateSerializer)) > 0,
        "the walk found none, so the two checks above asserted nothing",
    )


def test_reaching_one_by_name_on_every_thread() -> None:
    """``Model.from_record`` reached by twenty-four threads at once.

    The production shape: once per hydrated row of every result set, by name,
    before it is called. Every thread must get a bound method over the same
    immortal function and the same class — an object pinned under one thread
    and swapped under another would show here as a mismatch rather than as a
    crash.
    """
    wrapper = Model.__dict__["from_record"]
    func = wrapper.__func__
    mismatches: list[str] = []
    lock = threading.Lock()

    def reach() -> None:
        local: list[str] = []
        for _ in range(REACHES_PER_THREAD):
            bound = Model.from_record
            if bound.__func__ is not func or bound.__self__ is not Model:
                local.append(f"{bound!r}")
        if local:
            with lock:
                mismatches.extend(local)

    workers = [threading.Thread(target=reach) for _ in range(THREADS)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    check(
        "24 threads x 2000 reaches of Model.from_record all resolve identically",
        not mismatches,
        f"{len(mismatches)} mismatched reaches, first {mismatches[:1]}",
    )
    check(
        "the classmethod wrapper is immortal",
        is_immortal(wrapper),
        "Model's metaclass stopped pinning the descriptors it finishes",
    )
    check(
        "the function inside it is immortal",
        is_immortal(func),
        "the wrapper is pinned and the function is not — the reach builds a "
        "bound method around the FUNCTION, so this is the half that scales",
    )


def test_a_cached_property_is_not_pinned() -> None:
    """The one descriptor kind the pin deliberately skips.

    A ``cached_property`` stores its answer on the INSTANCE. Pinning the
    descriptor would pin the thing that computes the value and not the value,
    and on a per-request object the value is per-request — so the two must not
    be treated as the same object. The class around it is pinned normally.
    """
    descriptor = Cached.__dict__["doubled"]
    check(
        "the class itself is pinned",
        is_immortal(Cached),
        "pin_class did not run on the probe, so the checks below say nothing",
    )
    check(
        "the cached_property descriptor is left ordinary",
        not is_immortal(descriptor),
        "pin_descriptors reached a cached_property: it is not a property, and "
        "what a reader of that name gets back lives on the instance",
    )
    first = Cached(2)
    second = Cached(3)
    check(
        "and its value is per instance, computed once",
        first.doubled == [2, 2]
        and second.doubled == [3, 3]
        and first.doubled is first.doubled,
        f"{first.doubled} / {second.doubled}",
    )
    check(
        "the per-instance value is ordinary",
        not is_immortal(first.doubled),
        "a per-instance value that is immortal is a leak per instance",
    )


def test_the_reader_distinguishes() -> None:
    """A class nobody pinned reaches ordinary descriptors.

    Without this, an ``is_immortal`` that answered True for everything would
    make every check above pass while asserting nothing.
    """
    found = descriptors(Unpinned)
    names = {d.name for d in found}
    check(
        "the walk finds all three descriptor kinds on the control class",
        {"build", "stat", "thing"} <= names,
        f"found {sorted(names)}",
    )
    own = [d for d in found if d.owner == "Unpinned"]
    check(
        "none of the control's wrappers is immortal",
        not any(is_immortal(d.obj) for d in own),
        "the control class reads as pinned",
    )
    check(
        "nor any of the callables inside them",
        not any(is_immortal(held) for d in own for held in d.held),
        "the control class's functions read as pinned",
    )
    pin_class(Unpinned)
    own = [d for d in descriptors(Unpinned) if d.owner == "Unpinned"]
    check(
        "and pin_class pins all of them, wrapper and callable",
        all(is_immortal(d.obj) for d in own)
        and all(is_immortal(held) for d in own for held in d.held),
        f"still ordinary — wrappers "
        f"{[d.name for d in own if not is_immortal(d.obj)]}, callables "
        f"{[d.name for d in own if not all(is_immortal(h) for h in d.held)]}",
    )


def main() -> bool:
    print("=" * 70)
    print("Descriptor pinning")
    print("=" * 70)
    test_module_level_pinned_classes_carry_pinned_descriptors()
    test_what_those_descriptors_hold_is_pinned()
    test_serializer_classes_are_covered()
    test_a_class_created_after_import_is_pinned_too()
    test_reaching_one_by_name_on_every_thread()
    test_a_cached_property_is_not_pinned()
    test_the_reader_distinguishes()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
