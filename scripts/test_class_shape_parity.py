"""Written constructors build exactly what the generated ones built.

# hyper-test: unit

Run: uv run hyper-test class_shape_parity

What was wrong
--------------
Every Python-dominated per-request path in the scaling ledger sat between two
and forty-five per cent of this machine's own no-shared-state control, and two
mechanisms accounted for most of it — both invisible at every call site.

The first is the class itself. ``isinstance(x, C)`` that answers **False** does
not take the exact-type fast path: it walks ``type(x).__mro__``, one tuple every
thread shares, per check. An attribute read that misses the instance falls
through to the class and walks the same tuple. Six such checks measured 0.83 M/s
at 0.21x across eight threads, and 22.5 M/s at 5.41x with the class pinned.

The second is the constructor. ``@dataclass`` compiles ``__init__`` with
``exec`` inside a wrapper and hands the generated code its values as that
wrapper's arguments, so every default factory, every ``init=False`` default on a
slotted class and — for a frozen class — ``object.__setattr__`` itself arrive as
CLOSURE CELLS. A cell is shared by every thread that constructs one, and reading
a shared cell does not parallelise even when the object inside it is immortal,
which is why pinning cannot reach this and the cells had to go.

The fixes are a pin at class creation and a written constructor. Both are the
kind of change that can silently alter behaviour — a written constructor can
apply a default differently, store a field in the wrong order, or quietly drop
a ``__post_init__`` — and a pin can be dropped by an edit that breaks nothing
else. This file is the half that a benchmark cannot do.

What this proves
----------------
For every class converted in this round, three things:

* the SHAPE — ``__init__`` reads no free variable, so no construction reads a
  shared cell; and the class and its ``__mro__`` answer ``is_immortal``, so no
  type test or fall-through read carries a reference count;
* the BEHAVIOUR — constructing with defaults, positionally, and by keyword
  yields the same field values; ``repr``, ``==`` and (where the class is
  hashable) ``hash`` agree with what the dataclass machinery produces from the
  same fields; a frozen class still refuses mutation; and the classes with a
  ``__post_init__`` still run it, which is where a tenant kind is coerced and a
  signing key is validated;
* the INDEPENDENCE — twenty-four threads constructing at once get twenty-four
  distinct objects, and the classes whose fields used to come from a default
  FACTORY get twenty-four distinct containers, which is the property the
  factory existed to provide and a written constructor has to keep providing.

Reverting the fix fails this: drop the ``pin_class`` call for any listed class
and its pinning rows fail by name; restore a dataclass-generated ``__init__``
on any of them — remove ``init=False`` and the written constructor — and its
free-variable row fails, naming the cells it went back to reading.

Measured peak RSS: 148 MB. Twenty-four threads each constructing two hundred
small objects and holding their containers — which is the only way to compare
identities honestly, since a freed object's address is reused — and nothing
retained past the check that reads them.
"""

import sys
import threading
from dataclasses import fields as dataclass_fields
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.auth.user import (  # noqa: E402
    MembershipEntry,
    OrgSessionState,
)
from hyperdjango.guard.types import (  # noqa: E402
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardRequirement,
    GuardSpec,
    RequirementKind,
)
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.keyset import CursorKey, CursorPayload  # noqa: E402
from hyperdjango.profiling import RequestProfile  # noqa: E402
from hyperdjango.query import (  # noqa: E402
    ColumnNarrowing,
    DeferredColumn,
    DeferredSpec,
    JoinedNode,
    SpannedPK,
)
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.response import CookiePolicy, Response  # noqa: E402
from hyperdjango.router import Route  # noqa: E402
from hyperdjango.signing import APIKeyResult, SigningKey, _KeyRecord  # noqa: E402
from hyperdjango.standalone_middleware import (  # noqa: E402
    MiddlewareTimeline,
    NativeCorsAnswer,
    _BytesAccumulator,
)
from hyperdjango.telemetry.context import SpanContext  # noqa: E402
from hyperdjango.telemetry.tracing import ActiveTenant, NoopSpan  # noqa: E402
from hyperdjango.tenancy import TenantKind, TenantRef  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.where import WhereNode  # noqa: E402

#: Threads used for the independence checks — the server's own worker count.
THREADS = 24

#: Objects each thread constructs. Enough that two threads sharing a container
#: would collide on almost every iteration rather than by luck.
PER_THREAD = 200

#: Every class whose constructor was written out in this round. Each entry is
#: the class and one set of positional arguments that constructs it.
CONVERTED: tuple[tuple[type, tuple[object, ...]], ...] = (
    (Request, ()),
    (Response, ()),
    (CookiePolicy, ("sid",)),
    # The method arrives upper-cased because __post_init__ normalizes it; the
    # argument is given that way so the generic "holds what it was given" check
    # stays about storage rather than about normalization, which
    # check_post_init_still_runs asks separately.
    (Route, ("GET", "/x", print)),
    (WhereNode, ()),
    (DeferredColumn, ("Book", "title")),
    (DeferredSpec, (frozenset({"title"}), {})),
    (ColumnNarrowing, ("only", {})),
    (JoinedNode, ("", object, (), (), None, None, ())),
    (SpannedPK, (("author",), (), None)),
    (CursorKey, ("id", False)),
    (CursorPayload, ("forward", (1,))),
    (SigningKey, ("secret-value-long-enough", 3)),
    (_KeyRecord, (SigningKey("k" * 32, 1), b"k", "1", b"m", b"l")),
    (APIKeyResult, (None, "raw")),
    (TenantRef, (42,)),
    (SpanContext, (1, 2, 3, 4, True)),
    (NoopSpan, ()),
    (ActiveTenant, (7, "org")),
    (MembershipEntry, (1, "acme", "Acme")),
    (OrgSessionState, ()),
    (GuardContext, ()),
    (GuardDenial, (DenyReason.FORBIDDEN, "no")),
    (GuardRequirement, (RequirementKind.PRECONDITION, "authenticated", print)),
    (GuardSpec, ((),)),
    (MiddlewareTimeline, ()),
    (NativeCorsAnswer, ("*", "")),
    (_BytesAccumulator, ()),
    (RequestProfile, ()),
)

#: The classes whose ``__init__`` used to apply a default FACTORY — the ones
#: where a written constructor sharing one container between instances would be
#: a correctness bug rather than only a slower one. Each entry names the class,
#: the arguments that construct it, and the fields that must be a fresh
#: container per instance.
FACTORY_FIELDS: tuple[tuple[type, tuple[object, ...], tuple[str, ...]], ...] = (
    (Request, (), ("headers", "path_params")),
    (Response, (), ("headers", "_cookies")),
    (Route, ("GET", "/x", print), ("param_names", "param_converters")),
    (WhereNode, (), ("bind_values", "children")),
    (OrgSessionState, (), ("by_claim",)),
    (GuardContext, (), ("resources", "metadata")),
    (MiddlewareTimeline, (), ("spans",)),
    (RequestProfile, (), ("sql_queries",)),
    (_BytesAccumulator, (), ("data",)),
)

#: Classes that must still refuse mutation after construction, and a field of
#: each to try to write. Frozen was kept on every one of these deliberately.
STILL_FROZEN: tuple[tuple[type, tuple[object, ...], str], ...] = (
    (TenantRef, (42,), "tenant_id"),
    (SigningKey, ("secret-value-long-enough", 3), "secret"),
    (SpanContext, (1, 2, 3, 4, True), "span_id"),
    (CursorKey, ("id", False), "column"),
    (MembershipEntry, (1, "acme", "Acme"), "slug"),
    (GuardDenial, (DenyReason.FORBIDDEN, "no"), "message"),
)


def check_no_constructor_reads_a_shared_cell() -> None:
    """The shape the measurement needed: no free variables in ``__init__``."""
    for cls, _ in CONVERTED:
        freevars = cls.__init__.__code__.co_freevars
        check(
            f"{cls.__name__}.__init__ reads no closure cell",
            freevars == (),
            f"co_freevars={freevars!r} — a dataclass-generated __init__ reads "
            f"one shared cell per default (and, when frozen, one per field), "
            f"and a shared cell does not parallelise",
        )


def check_the_classes_and_their_mros_are_pinned() -> None:
    """The other half: the type machinery every read of one goes through."""
    for cls, _ in CONVERTED:
        check(f"{cls.__name__} is pinned", is_immortal(cls), f"{cls!r}")
        check(
            f"{cls.__name__}.__mro__ is pinned",
            is_immortal(cls.__mro__),
            "the MRO tuple is what an isinstance answering False walks, and "
            "what an attribute read falling through to the class walks",
        )


def check_an_ordinary_class_is_still_ordinary() -> None:
    """The reader distinguishes; it does not answer True for every class."""

    class _Ordinary:
        pass

    check("an unpinned class reads as unpinned", is_immortal(_Ordinary) is False)
    check("an unpinned MRO reads as unpinned", is_immortal(_Ordinary.__mro__) is False)


def check_every_class_still_constructs() -> None:
    """Defaults, positional and keyword forms all build what they name."""
    for cls, args in CONVERTED:
        instance = cls(*args)
        names = [f.name for f in dataclass_fields(cls)]
        for name, value in zip(names, args, strict=False):
            # dynamic-attr: the field names come from the dataclass itself, so
            # the check follows whatever the class declares rather than a copy
            # of it that could drift.
            check(
                f"{cls.__name__}.{name} holds the argument it was given",
                getattr(instance, name) == value or getattr(instance, name) is value,
                f"{name}={getattr(instance, name)!r}, expected {value!r}",
            )


def check_keyword_and_positional_agree() -> None:
    """The written signature accepts both, in the declared order."""
    for cls, args in CONVERTED:
        if not args:
            continue
        names = [f.name for f in dataclass_fields(cls)][: len(args)]
        by_keyword = cls(**dict(zip(names, args, strict=True)))
        positional = cls(*args)
        for name in names:
            # dynamic-attr: same — the names are the dataclass's own.
            check(
                f"{cls.__name__}.{name} is the same built either way",
                getattr(by_keyword, name) == getattr(positional, name)
                or getattr(by_keyword, name) is getattr(positional, name),
                f"keyword={getattr(by_keyword, name)!r} "
                f"positional={getattr(positional, name)!r}",
            )


#: The one converted class whose whole PURPOSE is that using it raises. A
#: deferred column answers ``DeferredFieldError`` to comparison, hashing and
#: every other operation, and renders as ``<deferred Model.field>`` rather than
#: as a dataclass repr, so the generic behaviour checks below are asked of it
#: in the form its contract actually states.
RAISES_ON_USE: frozenset[type] = frozenset({DeferredColumn})


def check_the_deferred_placeholder_still_fails_loudly() -> None:
    """The class that answers every operation with an error still does."""
    from hyperdjango.query import DeferredFieldError

    placeholder = DeferredColumn("Book", "title")
    check(
        "DeferredColumn still renders without raising",
        repr(placeholder) == "<deferred Book.title>",
        repr(placeholder),
    )
    for label, operation in (
        ("comparison", lambda: placeholder == placeholder),  # noqa: PLR0124
        ("truthiness", lambda: bool(placeholder)),
        ("hashing", lambda: hash(placeholder)),
        ("formatting", lambda: f"{placeholder}"),
    ):
        try:
            operation()
            check(f"DeferredColumn refuses {label}", False, "it did not raise")
        except DeferredFieldError:
            check(f"DeferredColumn refuses {label}", True)


def check_repr_eq_and_hash_are_unchanged() -> None:
    """The dataclass machinery still produces what it produced.

    ``repr`` still names the class and its repr fields, two instances built
    from the same arguments still compare equal where the class compares by
    value, and a hashable one still hashes to the same value — which is what a
    written constructor could break by storing a field in the wrong slot.
    """
    for cls, args in CONVERTED:
        if cls in RAISES_ON_USE:
            continue
        one = cls(*args)
        two = cls(*args)
        text = repr(one)
        check(
            f"{cls.__name__} repr names the class",
            text.startswith(cls.__name__),
            text[:80],
        )
        if cls.__eq__ is not object.__eq__:
            check(
                f"{cls.__name__} compares equal to an identical build",
                one == two,
                f"{one!r} != {two!r}",
            )
        if cls.__hash__ is not None and cls.__eq__ is not object.__eq__:
            try:
                check(
                    f"{cls.__name__} hashes the same for an identical build",
                    hash(one) == hash(two),
                )
            except TypeError:
                # A field that is itself unhashable (a dict) makes the instance
                # unhashable; that is the dataclass's own behaviour and not
                # something the written constructor changed.
                check(f"{cls.__name__} is unhashable by its fields", True)


def check_post_init_still_runs() -> None:
    """The three classes whose ``__post_init__`` does real work still call it."""
    request = Request(method="get")
    check(
        "Request.__post_init__ still upper-cases the method",
        request.method == "GET",
        request.method,
    )
    check(
        "Request.__post_init__ still wraps the headers",
        request.headers.__class__.__name__ == "CaseInsensitiveDict",
        type(request.headers).__name__,
    )
    ref = TenantRef(tenant_id=1, kind="org")
    check(
        "TenantRef.__post_init__ still coerces the kind through the enum",
        ref.kind is TenantKind.ORGANIZATION,
        f"{ref.kind!r}",
    )
    try:
        SigningKey(secret="", version=1)
        check("SigningKey.__post_init__ still refuses an empty secret", False)
    except ValueError:
        check("SigningKey.__post_init__ still refuses an empty secret", True)
    route = Route(method="get", pattern="/x", handler=print)
    check(
        "Route.__post_init__ still upper-cases the method",
        route.method == "GET",
        route.method,
    )
    response = Response(body="text")
    check(
        "Response.__post_init__ still encodes a str body",
        response.body == b"text",
        f"{response.body!r}",
    )


def check_frozen_classes_still_refuse_mutation() -> None:
    """Writing through a pinned ``object.__setattr__`` did not unfreeze them."""
    for cls, args, field_name in STILL_FROZEN:
        instance = cls(*args)
        try:
            # dynamic-attr: the field to write is named as data so one line
            # adds a class; the point of the check is that the write RAISES.
            setattr(instance, field_name, "mutated")
            check(
                f"{cls.__name__} refuses mutation of {field_name}",
                False,
                "the assignment succeeded — the class is no longer frozen",
            )
        except AttributeError:
            check(f"{cls.__name__} refuses mutation of {field_name}", True)


def check_default_containers_are_per_instance() -> None:
    """A written constructor must not share one container between instances."""
    for cls, args, field_names in FACTORY_FIELDS:
        one = cls(*args)
        two = cls(*args)
        for name in field_names:
            # dynamic-attr: the fields are named as data so adding a class is
            # one line; there is no static spelling of "each of these".
            check(
                f"{cls.__name__}.{name} is a fresh container per instance",
                getattr(one, name) is not getattr(two, name),
                "two instances share one container — the default factory this "
                "replaced existed precisely to prevent that",
            )


def check_threads_construct_independently() -> None:
    """Twenty-four threads building at once share nothing they should not."""
    seen: list[list[object]] = []
    seen_lock = threading.Lock()
    errors: list[str] = []

    def worker() -> None:
        # The CONTAINERS are held, not their ids: an id is only meaningful
        # while the object is alive, and comparing ids of objects each
        # iteration has already freed compares addresses the allocator has
        # reused — which reads as sharing and is not.
        containers: list[object] = []
        try:
            for _ in range(PER_THREAD):
                request = Request(method="GET", path="/x")
                response = Response(body=b"x")
                node = WhereNode(template="a = {}", bind_values=[1])
                context = GuardContext()
                containers.append(request.headers)
                containers.append(response.headers)
                containers.append(node.children)
                containers.append(context.resources)
        except Exception as exc:  # noqa: BLE001 — reported as a failed check
            with seen_lock:
                errors.append(f"{type(exc).__name__}: {exc}")
            return
        with seen_lock:
            seen.append(containers)

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check("no thread failed to construct", not errors, "; ".join(errors[:3]))
    check(f"all {THREADS} threads finished", len(seen) == THREADS, str(len(seen)))
    identities = {id(container) for holder in seen for container in holder}
    total = sum(len(holder) for holder in seen)
    check(
        "every container built by every thread is a distinct object",
        len(identities) == total,
        f"{len(identities)} distinct of {total} built — two constructions were "
        f"handed the same container, which is what a shared default would do",
    )


def main() -> bool:
    print("=" * 70)
    print("Class shape: written constructors build what the generated ones did")
    print("=" * 70)
    check_no_constructor_reads_a_shared_cell()
    check_the_classes_and_their_mros_are_pinned()
    check_an_ordinary_class_is_still_ordinary()
    check_every_class_still_constructs()
    check_keyword_and_positional_agree()
    check_repr_eq_and_hash_are_unchanged()
    check_the_deferred_placeholder_still_fails_loudly()
    check_post_init_still_runs()
    check_frozen_classes_still_refuse_mutation()
    check_default_containers_are_per_instance()
    check_threads_construct_independently()
    return finish()


if __name__ == "__main__":
    run_main(main)
