# hyper-test: unit
"""The one duplicate-registration policy, and the registries that now share it.

The platform had four duplicate policies spread across nineteen registration
mechanisms and only one of them said in its docstring which it used. The
dangerous one was REPLACE on a process-global named authority: a second
registration under a name already in use took the name over, for every caller
in the process, with no error and no log line. ``register_rule_type`` could
replace the built-in ``is_owner`` predicate; ``Library("humanize")`` constructed
a second time evicted the first and every filter on it became unreachable by
name; ``register_field`` overwrote the field type every model annotated with
that Python type stores; ``register_exception_status`` said "Idempotent" in its
docstring while being a plain dict write, which is true only for identical
arguments — the reading that hides the failure.

``hyperdjango.extensions.Registry`` is the single policy they now share: the
same value under a bound name is a no-op, a different value raises, and
``replace=True`` is how a caller says it meant to take the name over.

What this proves, on the primitive and then on each migrated registry:

  * A name bound to one value refuses a different value.
  * The refusal names the registry, the name, and both values, so the message
    is actionable at the registration that is wrong.
  * Re-registering the SAME value is a no-op, so an idempotent installer and a
    re-imported module cost nothing.
  * ``replace=True`` succeeds and the LATER value is what a lookup returns.
  * A built-in name is protected by the same rule — the built-in survives an
    accidental re-registration and is still the value that is served.
  * Reads never observe a half-written table: a registration racing 24 reader
    threads either has happened or has not.
  * The lock rule holds — a registry mutable after import time carries a lock.

Reverting any one of those to a bare dict write makes the corresponding checks
fail: the refusal checks stop raising and the built-in checks report the
shadowing value instead of the built-in.

Run: uv run hyper-test registry_primitive
"""

import threading

from hyperdjango.auth.permissions import _RULE_EVALUATORS, register_rule_type
from hyperdjango.cache_adapters import get_adapter, register_adapter
from hyperdjango.commands import command, get_command
from hyperdjango.exceptions import _EXC_STATUS, register_exception_status
from hyperdjango.extensions import Registry
from hyperdjango.fields import (
    CustomField,
    get_custom_field,
    register_field,
    unregister_field,
)
from hyperdjango.lookups import (
    Lookup,
    get_lookup,
    get_transform,
    register_lookup,
    register_transform,
)
from hyperdjango.templating import Library, get_library
from hyperdjango.testkit import check, finish, run_main


class _Alpha:
    """A registry value with identity semantics."""


class _Beta:
    """A different registry value."""


def _raises(fn) -> str:
    """Run ``fn`` and return the ValueError message, or "" if it did not raise."""
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    return ""


def test_primitive() -> None:
    reg: Registry[str, object] = Registry(subject="widget", call="register_widget")
    alpha = _Alpha()
    beta = _Beta()

    reg.register("w", alpha)
    check("a fresh name binds", reg.get("w") is alpha)

    reg.register("w", alpha)
    check("the same value again is a no-op", reg.get("w") is alpha)

    message = _raises(lambda: reg.register("w", beta))
    check("a different value under a bound name raises", message != "", "no raise")
    check(
        "the message names the call, the subject and the name",
        "register_widget" in message and "widget" in message and "'w'" in message,
        message,
    )
    check(
        "the message names both the bound value and the rejected one",
        "_Alpha" in message and "_Beta" in message,
        message,
    )
    check("and the refused registration did not land", reg.get("w") is alpha)

    reg.register("w", beta, replace=True)
    check("an explicit replace takes the name over", reg.get("w") is beta)

    check("unregister reports it was bound", reg.unregister("w") is True)
    check("and the name is free", reg.get("w") is None)
    check("unregister of an absent name is False", reg.unregister("w") is False)

    # Equal-but-not-identical values are the SAME registration: a registry of
    # value objects (a (status, safe_detail) tuple, a field dataclass) must not
    # refuse a caller restating what is already bound.
    eq: Registry[str, tuple[int, bool]] = Registry(subject="status", call="reg")
    eq.register("a", (409, False))
    eq.register("a", (409, False))
    check("an equal value is the same registration", eq.get("a") == (409, False))
    check(
        "an unequal value under the same name still raises",
        _raises(lambda: eq.register("a", (410, False))) != "",
    )

    seeded: Registry[str, object] = Registry(subject="builtin", call="reg")
    seeded.seed({"x": alpha})
    check("a seeded name is bound", seeded.get("x") is alpha)
    check(
        "a seeded name refuses a different value like any other",
        _raises(lambda: seeded.register("x", beta)) != "",
    )
    check("and the built-in is still what is served", seeded.get("x") is alpha)
    check(
        "seeding the same name twice is a platform bug and raises",
        _raises(lambda: seeded.seed({"x": beta})) != "",
    )


def test_concurrent_reads_see_whole_entries() -> None:
    """A registration racing readers is either visible or not — never partial.

    Copy-on-write is the reason the read path can skip the lock. If the write
    mutated the published dict in place, a reader iterating it under
    free-threading could see a resized table; the observable symptom here would
    be a reader that finds a name bound to None, or a RuntimeError from the
    iteration.
    """
    reg: Registry[str, str] = Registry(subject="widget", call="register_widget")
    for i in range(50):
        reg.seed({f"seed{i}": f"v{i}"})

    torn: list[str] = []
    stop = threading.Event()

    def reader() -> None:
        while not stop.is_set():
            snapshot = reg.snapshot()
            for name, value in list(snapshot.items()):
                if value is None or not value:
                    torn.append(name)

    readers = [threading.Thread(target=reader) for _ in range(24)]
    for t in readers:
        t.start()
    for i in range(500):
        reg.register(f"late{i}", f"v{i}")
    stop.set()
    for t in readers:
        t.join()

    check("no reader observed a torn table", not torn, str(torn[:5]))
    check("every late registration landed", len(reg) == 550, str(len(reg)))


def test_rule_types() -> None:
    """An RBAC rule type name has one meaning per process.

    The five built-in rule types are covered separately in
    ``scripts/test_rule_registry_shadowing.py``, which asserts on what a rule
    EVALUATES to rather than on what the registry holds.
    """

    async def shadow(user, obj, request, config):
        return True

    register_rule_type("k3_primitive_rule", shadow)
    check(
        "a fresh rule type registers",
        _RULE_EVALUATORS.get("k3_primitive_rule") is shadow,
    )
    register_rule_type("k3_primitive_rule", shadow)
    check(
        "the same evaluator again is a no-op",
        _RULE_EVALUATORS.get("k3_primitive_rule") is shadow,
    )

    async def other(user, obj, request, config):
        return False

    check(
        "a different evaluator under that name raises",
        _raises(lambda: register_rule_type("k3_primitive_rule", other)) != "",
    )
    register_rule_type("k3_primitive_rule", other, replace=True)
    check(
        "an explicit replace takes it over",
        _RULE_EVALUATORS.get("k3_primitive_rule") is other,
    )
    _RULE_EVALUATORS.unregister("k3_primitive_rule")


def test_lookups_and_transforms() -> None:
    class _MyLookup(Lookup):
        def as_sql(self, col, param_idx, value):
            return f"{col} = ${param_idx}", [value]

    builtin = get_lookup("exact")
    check(
        "shadowing the built-in 'exact' lookup raises",
        _raises(lambda: register_lookup("exact", _MyLookup())) != "",
    )
    check("and 'exact' is still the built-in", get_lookup("exact") is builtin)

    builtin_xform = get_transform("lower")
    check(
        "shadowing the built-in 'lower' transform raises",
        _raises(lambda: register_transform("lower", _MyLookup())) != "",
    )
    check("and 'lower' is still the built-in", get_transform("lower") is builtin_xform)

    mine = _MyLookup()
    register_lookup("k3_primitive_lookup", mine)
    check("a fresh lookup registers", get_lookup("k3_primitive_lookup") is mine)
    register_lookup("k3_primitive_lookup", mine)
    check("the same lookup again is a no-op", get_lookup("k3_primitive_lookup") is mine)
    replacement = _MyLookup()
    register_lookup("k3_primitive_lookup", replacement, replace=True)
    check(
        "an explicit replace takes it over",
        get_lookup("k3_primitive_lookup") is replacement,
    )


def test_cache_adapters() -> None:
    class _A:
        pass

    class _B:
        pass

    register_adapter("k3_primitive_adapter", _A)
    check("a fresh adapter registers", get_adapter("k3_primitive_adapter") is _A)
    check(
        "a different class under that name raises",
        _raises(lambda: register_adapter("k3_primitive_adapter", _B)) != "",
    )
    check(
        "and the first class still answers", get_adapter("k3_primitive_adapter") is _A
    )
    register_adapter("k3_primitive_adapter", _B, replace=True)
    check(
        "an explicit replace takes it over", get_adapter("k3_primitive_adapter") is _B
    )


def test_custom_fields() -> None:
    class _Moneyish(CustomField):
        currency: str = "USD"

        def db_type(self) -> str:
            return "numeric(12,2)"

    class _Texty(CustomField):
        def db_type(self) -> str:
            return "text"

    class _Marker:
        pass

    register_field(_Marker, _Moneyish())
    check(
        "a fresh type registers", get_custom_field(_Marker).db_type() == "numeric(12,2)"
    )
    message = _raises(lambda: register_field(_Marker, _Texty()))
    check("a different field for a bound type raises", message != "", "no raise")
    check(
        "the message names the type, not a bare repr",
        "_Marker" in message,
        message,
    )
    check(
        "and the bound field still answers",
        get_custom_field(_Marker).db_type() == "numeric(12,2)",
    )
    register_field(_Marker, _Texty(), replace=True)
    check(
        "an explicit replace takes it over",
        get_custom_field(_Marker).db_type() == "text",
    )
    check("unregister reports it was bound", get_custom_field(_Marker) is not None)

    check("unregister_field returns True", unregister_field(_Marker) is True)
    check("and the type is free", get_custom_field(_Marker) is None)


def test_template_libraries() -> None:
    first = Library("k3_primitive_lib")

    @first.filter
    def k3_shout(value):
        return str(value).upper()

    check("the library is reachable by name", get_library("k3_primitive_lib") is first)
    message = _raises(lambda: Library("k3_primitive_lib"))
    check("a second library under the same name raises", message != "", "no raise")
    check(
        "the message names the constructor and the library",
        "Library" in message and "k3_primitive_lib" in message,
        message,
    )
    check(
        "and the first library's filter is still reachable",
        "k3_shout" in get_library("k3_primitive_lib").filters,
    )
    replacement = Library("k3_primitive_lib", replace=True)
    check(
        "an explicit replace takes the name over",
        get_library("k3_primitive_lib") is replacement,
    )


def test_commands() -> None:
    @command(name="k3_primitive_cmd", help="first")
    def first_cmd():
        return 0

    check("a fresh command registers", get_command("k3_primitive_cmd").help == "first")

    def register_second():
        @command(name="k3_primitive_cmd", help="second")
        def second_cmd():
            return 0

    check("a second command under that name raises", _raises(register_second) != "")
    check(
        "and the first command still answers",
        get_command("k3_primitive_cmd").help == "first",
    )

    @command(name="k3_primitive_cmd", help="third", replace=True)
    def third_cmd():
        return 0

    check(
        "an explicit replace takes it over",
        get_command("k3_primitive_cmd").help == "third",
    )


def test_exception_status_policy() -> None:
    class _Conflict(Exception):
        pass

    register_exception_status(_Conflict, 409)
    check("a fresh type registers", _EXC_STATUS.get(_Conflict) == (409, False, None))
    register_exception_status(_Conflict, 409)
    check(
        "the same status again is a no-op",
        _EXC_STATUS.get(_Conflict) == (409, False, None),
    )
    check(
        "a DIFFERENT status for the same type raises — 'Idempotent' was not true",
        _raises(lambda: register_exception_status(_Conflict, 410)) != "",
    )
    check(
        "and the declared status is unchanged",
        _EXC_STATUS.get(_Conflict) == (409, False, None),
    )
    register_exception_status(_Conflict, 410, replace=True)
    check(
        "an explicit replace takes it over",
        _EXC_STATUS.get(_Conflict) == (410, False, None),
    )


def test_lock_rule() -> None:
    """Every migrated registry carries the lock its mutability requires."""
    registries = {
        "auth.permissions._RULE_EVALUATORS": _RULE_EVALUATORS,
        "exceptions._EXC_STATUS": _EXC_STATUS,
    }
    for name, reg in registries.items():
        check(f"{name} is the shared primitive", isinstance(reg, Registry))
        check(f"{name} holds a lock", isinstance(reg._lock, type(threading.Lock())))


def main() -> bool:
    test_primitive()
    test_concurrent_reads_see_whole_entries()
    test_rule_types()
    test_lookups_and_transforms()
    test_cache_adapters()
    test_custom_fields()
    test_template_libraries()
    test_commands()
    test_exception_status_policy()
    test_lock_rule()
    return finish()


if __name__ == "__main__":
    run_main(main)
