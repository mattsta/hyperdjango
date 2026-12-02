#!/usr/bin/env python3
"""The three rules that decide whether an attribute read specialises.

# hyper-test: unit

Run: uv run hyper-test attr_specialise_rules

What was wrong
--------------
An attribute read off the application measured three per cent of this
machine's control across twenty-four threads while the read on the line above
it, off the same pinned object, measured a hundred. Pinning did not move it,
``__slots__`` was not involved, and the source of the two reads was identical.

The difference was the instruction. A ``LOAD_ATTR`` that the adaptive
interpreter specialises becomes an offset load; one it cannot specialise stays
generic and runs ``PyObject_GetAttr``, which on the free-threaded build takes
the OWNER's per-object critical section — so on an object every server thread
shares, that read is a process-wide serialisation point.

Which reads specialise is not visible in the source, and the rules that decide
it are not in any documentation. They are in ``Python/specialize.c`` and
``Objects/dictobject.c``, and they are surprising enough that this file states
them as executable facts rather than as a comment somebody has to trust:

1. **The shared-key table is seeded once, sorted, and capped.** A class's
   ``ht_cached_keys`` is filled at class creation from the compiler's sorted
   ``__static_attributes__`` and holds at most ``SHARED_KEYS_MAX_SIZE``
   entries (``_PyDict_NewKeysForClass``, ``Objects/dictobject.c:6802``).
   ``instance_has_key`` (``Python/specialize.c:1124``) answers from that table
   ALONE for a class whose instances use inline values — the instance's own
   dictionary is never consulted — and a name it cannot find takes the
   ``case ABSENT`` arm that sets a cooldown and returns WITHOUT specialising
   (``Python/specialize.c:1308``). So for a class that assigns more names to
   ``self`` than the table holds, which reads are fast is decided by the
   alphabet.

2. **Materialising an instance's ``__dict__`` unspecialises it.** With inline
   values still valid and a dictionary present, ``specialize_dict_access``
   fails outright (``Python/specialize.c:1080``), so one ``vars(obj)`` turns
   every later read of that instance generic.

3. **A staticmethod reached through ``self`` never specialises.** It is a
   non-overriding descriptor, and ``case NON_OVERRIDING`` with no instance
   shadow returns without specialising (``Python/specialize.c:1294``).

What this proves
----------------
Each rule, by building the case and asking the interpreter what the
instruction became — not by reading the source. The checks are written so that
a future interpreter which stops behaving this way fails them loudly, which is
the point: the platform's request path is shaped around these rules, and if
they change the shape should be revisited rather than silently kept.

The last two checks are the platform's own consequence of rule 1: the
application class assigns more names than the table holds, and the record its
request path reads instead is reached through a slot, which is classified
before the table is consulted at all.

Measured peak RSS: 49 MB. One interpreter, no threads, no database, no
server.
"""

import dis
import io

from hyperdjango.app import HyperApp, _ServeRecord
from hyperdjango.testkit import check, finish, run_main

#: How many times a read is executed before its adaptive form is read back.
#: The specialising counter backs off in tens, so a few thousand is past every
#: warm-up threshold and still costs microseconds.
WARM_ITERATIONS = 3000

#: Enough names to run any class's shared-key table dry twice over.
PROBE_NAMES = 64

#: Every specialised form ``LOAD_ATTR`` can take.
SPECIALISED_FORMS: frozenset[str] = frozenset(
    {
        "LOAD_ATTR_INSTANCE_VALUE",
        "LOAD_ATTR_WITH_HINT",
        "LOAD_ATTR_SLOT",
        "LOAD_ATTR_CLASS",
        "LOAD_ATTR_CLASS_WITH_METACLASS_CHECK",
        "LOAD_ATTR_PROPERTY",
        "LOAD_ATTR_GETATTRIBUTE_OVERRIDDEN",
        "LOAD_ATTR_METHOD_WITH_VALUES",
        "LOAD_ATTR_METHOD_NO_DICT",
        "LOAD_ATTR_METHOD_LAZY_DICT",
        "LOAD_ATTR_NONDESCRIPTOR_WITH_VALUES",
        "LOAD_ATTR_NONDESCRIPTOR_NO_DICT",
        "LOAD_ATTR_MODULE",
    }
)


def read_form(obj: object, name: str) -> str:
    """Warm one read of ``obj.name`` and report the form it settled on.

    A freshly compiled reader per call, because adaptive specialisation is per
    INSTRUCTION: reusing one reader would report whichever name warmed it
    first.
    """
    namespace: dict[str, object] = {}
    source = f"def read(o):\n    o.{name}\n"
    exec(compile(source, "<attr-rule-probe>", "exec"), namespace)  # noqa: S102
    reader = namespace["read"]
    for _ in range(WARM_ITERATIONS):
        reader(obj)
    listing = io.StringIO()
    dis.dis(reader, adaptive=True, file=listing)
    return next(
        line.split()[0]
        for line in listing.getvalue().splitlines()
        if "LOAD_ATTR" in line
    )


def is_specialised(obj: object, name: str) -> bool:
    return read_form(obj, name) in SPECIALISED_FORMS


def call_form(obj: object, name: str) -> str:
    """The form ``obj.name()`` settles on — a CALLED attribute, not a read.

    A call compiles the load with the method flag set, which is a different
    specialisation path from a bare read: a plain ``o.method`` without the
    call never specialises at all (``SPEC_FAIL_ATTR_METHOD``), so comparing a
    staticmethod against a method has to compare calls.
    """
    namespace: dict[str, object] = {}
    source = f"def call(o):\n    o.{name}()\n"
    exec(compile(source, "<attr-rule-probe>", "exec"), namespace)  # noqa: S102
    caller = namespace["call"]
    for _ in range(WARM_ITERATIONS):
        caller(obj)
    listing = io.StringIO()
    dis.dis(caller, adaptive=True, file=listing)
    return next(
        line.split()[0]
        for line in listing.getvalue().splitlines()
        if "LOAD_ATTR" in line
    )


def _seeded_class(count: int) -> type:
    """A class whose body assigns ``count`` names to ``self``, in order."""
    body = "\n".join(f"        self.a{i} = {i}" for i in range(count))
    source = f"class Seeded:\n    def __init__(self):\n{body}\n"
    namespace: dict[str, object] = {}
    exec(compile(source, "<seeded-class>", "exec"), namespace)  # noqa: S102
    return namespace["Seeded"]


def test_the_shared_key_table_is_capped() -> None:
    """Past a fixed number of names, a class's reads stop specialising."""
    instance = _seeded_class(PROBE_NAMES)()
    forms = {f"a{i}": read_form(instance, f"a{i}") for i in range(PROBE_NAMES)}
    specialised = {name for name, form in forms.items() if form in SPECIALISED_FORMS}
    check(
        f"a class that assigns {PROBE_NAMES} names to self has a cut: "
        f"{len(specialised)} of them specialise",
        0 < len(specialised) < PROBE_NAMES,
        f"{len(specialised)} of {PROBE_NAMES} specialised — the table this "
        f"platform's request path is shaped around is not behaving as a "
        f"capped table any more",
    )
    check(
        f"the cap is small ({len(specialised)} names), which is why a class "
        f"with a few dozen attributes runs into it",
        len(specialised) < 40,
        f"the cap measured {len(specialised)}, far above the "
        f"SHARED_KEYS_MAX_SIZE this rule assumes",
    )


def test_the_surviving_names_are_the_ones_that_SORT_first() -> None:
    """Which names survive the cap is decided by sorted order, not by use.

    The seeding walks ``__static_attributes__``, which the compiler emits
    sorted — so a class whose names are assigned in one order and sort in
    another keeps the sorted prefix, not the assigned one.
    """
    cls = _seeded_class(PROBE_NAMES)
    ordered = sorted(cls.__static_attributes__)
    instance = cls()
    specialised = [name for name in ordered if is_specialised(instance, name)]
    check(
        "the names that specialise are exactly a prefix of the SORTED name "
        "list, not of the assignment order",
        specialised == ordered[: len(specialised)],
        f"the surviving set is not a sorted prefix: {specialised[:8]}… against "
        f"{ordered[:8]}…",
    )
    assigned_order = [f"a{i}" for i in range(PROBE_NAMES)]
    check(
        "and it is NOT a prefix of the assignment order, which is what makes "
        "the rule surprising",
        specialised != assigned_order[: len(specialised)],
        "sorted order and assignment order agreed, so this class cannot tell "
        "the two rules apart — pick probe names that sort differently",
    )


def test_materialising_the_dict_unspecialises_every_read() -> None:
    """One ``vars(obj)`` turns every later read of that instance generic."""

    class Small:
        def __init__(self) -> None:
            self.a = 1
            self.b = 2

    instance = Small()
    check(
        "a read off an instance with a handful of attributes specialises",
        is_specialised(instance, "a"),
        "a two-attribute instance did not specialise at all, so this check "
        "cannot show what materialising the dict costs",
    )
    vars(instance)
    check(
        "and after vars(obj) the same read is generic again — a request path "
        "must never materialise an instance dictionary it then reads from",
        not is_specialised(instance, "a"),
        "materialising the dictionary no longer unspecialises the reads; the "
        "rule the request path is shaped around has changed",
    )


def test_a_staticmethod_reached_through_self_never_specialises() -> None:
    """``self.helper(...)`` on a staticmethod is a generic read, forever."""

    class Helpers:
        def __init__(self) -> None:
            self.value = 1

        @staticmethod
        def helper() -> int:
            return 1

        def method(self) -> int:
            return 2

    instance = Helpers()
    check(
        "an ordinary method CALLED through self specialises",
        call_form(instance, "method") in SPECIALISED_FORMS,
        f"an ordinary method call settled on {call_form(instance, 'method')}, "
        f"so this check cannot isolate what a staticmethod costs",
    )
    check(
        "a staticmethod called through self does NOT — call it on the "
        "module or the class instead",
        call_form(instance, "helper") not in SPECIALISED_FORMS,
        f"a staticmethod call settled on {call_form(instance, 'helper')}; the "
        f"module-level helpers this rule produced can go back to being "
        f"staticmethods",
    )


def test_the_application_class_is_past_the_cap() -> None:
    """The platform's own case: HyperApp assigns more names than the table holds."""
    names = sorted(HyperApp.__static_attributes__)
    check(
        f"HyperApp assigns {len(names)} names to self, past any plausible cap",
        len(names) > 30,
        f"HyperApp now assigns only {len(names)} names — if it is under the "
        f"cap, every one of its reads specialises and the serve record has "
        f"nothing left to do",
    )


def test_the_serve_record_is_reached_through_a_slot() -> None:
    """Which is why the request path reads one record through a slot instead.

    A slot is a member descriptor on the type, classified ``OBJECT_SLOT``
    before the shared-key table is consulted at all — so this read is immune
    to the cap however many names the application class grows.
    """
    app = HyperApp(title="rules")
    check(
        "the application reads its serve record through a slot",
        read_form(app, "_serve") == "LOAD_ATTR_SLOT",
        f"app._serve settled on {read_form(app, '_serve')}, not LOAD_ATTR_SLOT "
        f"— _ServeState must stay a slotted base of HyperApp",
    )
    record = app._serve
    for field_name in _ServeRecord.__slots__:
        check(
            f"and _serve.{field_name} is a slot read too",
            read_form(record, field_name) == "LOAD_ATTR_SLOT",
            f"_serve.{field_name} settled on {read_form(record, field_name)} "
            f"— the record must stay a slotted dataclass",
        )


def main() -> bool:
    print("=" * 70)
    print("attribute specialisation rules")
    print("=" * 70)
    test_the_shared_key_table_is_capped()
    test_the_surviving_names_are_the_ones_that_SORT_first()
    test_materialising_the_dict_unspecialises_every_read()
    test_a_staticmethod_reached_through_self_never_specialises()
    test_the_application_class_is_past_the_cap()
    test_the_serve_record_is_reached_through_a_slot()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
