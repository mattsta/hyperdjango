#!/usr/bin/env python3
# hyper-test: unit
"""A single-table model's queryset reaches its discriminator off its own class.

Run: uv run hyper-test sti_queryset_shape

What was wrong
--------------
A model that shares its parent's table gets a queryset class of its own, built
while the class statement runs, whose ``_build_where_tree`` appends
``type = 'child'`` to everything it compiles. That class was declared INSIDE the
metaclass, and its three methods reached the discriminator as closure variables
and the base as a zero-argument ``super()``. So every one of those calls — and
they run per QUERY, on every SELECT, COUNT, UPDATE and DELETE any single-table
model ever compiles — loaded three closure cells: the ``__class__`` cell
``super()`` compiles to, plus one for the column name and one for the row type.

A closure cell is ONE object shared by every thread in the process, and on the
free-threaded interpreter loading it is a contended reference count with no way
to pin it. Measured on this platform, the row this path drives read nineteen per
cent of the machine's control at twenty-four threads: the extra threads were
taking work away.

The discriminator is a property of the CLASS, so the class now carries it. One
subclass of the module-level :class:`STIQuerySet` is built per single-table
model with the column, the row type, the ready-made WHERE template and the
ready-made cache-key tuple in its class dict, where the model metaclass's
existing pin makes them immortal. The methods read them off ``type(self)`` and
name ``QuerySet`` as their base.

What this proves
----------------
* SHAPE: none of the three methods carries a free variable of any kind, none
  references ``super``, and the four constants are in the per-model class dict
  and immortal. Putting the closure version back fails every check here.
* BEHAVIOUR: each child compiles its OWN discriminator into SELECT, UPDATE and
  DELETE, with the value as a bind parameter and the column quoted; a caller's
  own filters survive beside it; and two children of one parent produce
  different compiled-SQL cache keys, which is what stops the shared cache from
  handing one child's SQL to the other. A constant bound to the wrong class —
  the failure mode a per-class class attribute could have that a closure could
  not — is exactly what the two-children checks catch.
* COMPOSED: a child of a parent whose manager composes queryset mixins gets
  the parent's composition first and the discriminator layer last, exactly one
  such layer even three levels down, every class on that MRO immortal, and a
  cache key that carries the mixins' state and its own row type.

Measured peak RSS: below the runner's sampling floor — the run JSON reports
0.0 MB for a file this short. It imports what ``test_no_super_on_request_paths``
imports, which the same run measured at 132 MB, and builds four model classes
and a handful of compiled statements on top of that.
"""

from hyperdjango.immortal import is_immortal
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin
from hyperdjango.models import Field, STIQuerySet
from hyperdjango.query import QuerySet
from hyperdjango.tenancy import TenantMixin
from hyperdjango.testkit import check, finish, run_main

#: The three per-query hooks the generated class inherits.
HOOKS: tuple[str, ...] = (
    "_build_where_tree",
    "_mixin_cache_key",
    "_collect_mixin_params",
)

#: The four constants the metaclass compiles into each per-model class.
CONSTANTS: tuple[str, ...] = (
    "_sti_column",
    "_sti_type",
    "_sti_where_template",
    "_sti_mixin_key",
)


class Vehicle(TimestampMixin):
    class Meta:
        table = "sti_shape_vehicles"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="vehicle")
    name: str = Field(default="")


class Car(Vehicle):
    class Meta:
        sti = True
        sti_type = "car"

    doors: int = Field(default=4)


class Truck(Vehicle):
    class Meta:
        sti = True
        sti_type = "truck"

    payload_tons: int = Field(default=0)


class Boat(Vehicle):
    """A child that renames the discriminator column, to prove it is per class."""

    class Meta:
        sti = True
        sti_type = "boat"
        sti_column = "kind"

    draft_m: float = Field(default=0.0)


class Ledger(SoftDeleteMixin, TenantMixin, TimestampMixin):
    """A parent whose manager composes two queryset mixins."""

    class Meta:
        table = "sti_shape_ledgers"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="ledger")
    name: str = Field(default="")


class Invoice(Ledger):
    class Meta:
        sti = True
        sti_type = "invoice"


class OverdueInvoice(Invoice):
    """Three levels on one table: the discriminator layer must not stack."""

    class Meta:
        sti = True
        sti_type = "overdue"


def test_the_hooks_carry_no_cells() -> None:
    for hook in HOOKS:
        code = STIQuerySet.__dict__[hook].__code__
        check(
            f"STIQuerySet.{hook} carries no free variables",
            code.co_freevars == (),
            f"freevars={code.co_freevars} — the discriminator belongs on the "
            f"class, not in a cell every thread in the process shares",
        )
        check(
            f"STIQuerySet.{hook} does not reference super",
            "super" not in code.co_names,
            f"co_names={code.co_names}",
        )


def test_each_child_carries_its_own_constants() -> None:
    for model, column, row_type in (
        (Car, "type", "car"),
        (Truck, "type", "truck"),
        (Boat, "kind", "boat"),
        (Invoice, "type", "invoice"),
        (OverdueInvoice, "type", "overdue"),
    ):
        queryset_class = type(model.objects)
        check(
            f"{model.__name__}'s manager is a class of its own",
            queryset_class is not STIQuerySet
            and issubclass(queryset_class, STIQuerySet),
            f"{queryset_class}",
        )
        held = queryset_class.__dict__
        for constant in CONSTANTS:
            check(
                f"{model.__name__}.{constant} is in its own class dict",
                constant in held,
                f"{sorted(held)}",
            )
            check(
                f"{model.__name__}.{constant} is immortal",
                constant in held and is_immortal(held[constant]),
                "the metaclass pin must reach it — an ordinary constant read "
                "per query is the contended reference count this replaced",
            )
        check(
            f"{model.__name__} knows its discriminator column",
            held.get("_sti_column") == column,
            f"{held.get('_sti_column')!r}",
        )
        check(
            f"{model.__name__} knows its row type",
            held.get("_sti_type") == row_type,
            f"{held.get('_sti_type')!r}",
        )
        check(
            f"{model.__name__}'s WHERE template quotes the column",
            held.get("_sti_where_template") == f'"{column}" = {{}}',
            f"{held.get('_sti_where_template')!r}",
        )
        check(
            f"{model.__name__}'s cache key names column and type",
            held.get("_sti_mixin_key") == ("sti", column, row_type),
            f"{held.get('_sti_mixin_key')}",
        )


def test_every_compiled_query_carries_the_discriminator() -> None:
    for model, column, row_type in (
        (Car, "type", "car"),
        (Truck, "type", "truck"),
        (Boat, "kind", "boat"),
    ):
        compiled = model.objects.filter().to_sql()
        check(
            f"{model.__name__}: SELECT filters on its own column",
            f'"{column}" = ' in compiled.sql,
            compiled.sql,
        )
        check(
            f"{model.__name__}: SELECT binds its own row type",
            compiled.params == [row_type],
            f"{compiled.params}",
        )

        updated = model.objects.filter().to_sql(
            kind="update", update_values={"name": "x"}
        )
        check(
            f"{model.__name__}: UPDATE carries the discriminator",
            f'"{column}" = ' in updated.sql and row_type in updated.params,
            f"{updated.sql} {updated.params}",
        )

        deleted = model.objects.filter().to_sql(kind="delete")
        check(
            f"{model.__name__}: DELETE carries the discriminator",
            f'"{column}" = ' in deleted.sql and row_type in deleted.params,
            f"{deleted.sql} {deleted.params}",
        )


def test_a_callers_own_filters_survive_beside_it() -> None:
    compiled = Car.objects.filter(name="herbie").order_by("id").to_sql()
    check(
        "the caller's clause is compiled",
        '"name"' in compiled.sql and "herbie" in compiled.params,
        f"{compiled.sql} {compiled.params}",
    )
    check(
        "and the discriminator is still there",
        '"type" = ' in compiled.sql and "car" in compiled.params,
        f"{compiled.sql} {compiled.params}",
    )
    check(
        "both bind values reach the statement",
        len(compiled.params) == 2,
        f"{compiled.params}",
    )


def test_two_children_do_not_share_a_cache_key() -> None:
    car = Car.objects.filter()._mixin_cache_key()
    truck = Truck.objects.filter()._mixin_cache_key()
    check(
        "each child contributes its own compiled-SQL cache key",
        car != truck,
        f"{car} == {truck} — the shared cache would hand one child's SQL to the other",
    )
    check("the car's key names the car", car == ("sti", "type", "car"), f"{car}")
    check("the truck's key names the truck", truck == ("sti", "type", "truck"))

    params: list[object] = []
    Car.objects.filter()._collect_mixin_params(params)
    check("the bind params carry the row type", params == ["car"], f"{params}")


def test_a_composed_child_is_shaped_and_pinned() -> None:
    """The child of a mixin parent: mixin part first, one discriminator, pinned."""
    parent_qs = type(Ledger.objects)
    for model in (Invoice, OverdueInvoice):
        queryset_class = type(model.objects)
        check(
            f"{model.__name__}'s queryset is the parent's composition, then the discriminator",
            queryset_class.__bases__ == (parent_qs, STIQuerySet),
            f"bases={queryset_class.__bases__}",
        )
        layers = [
            c
            for c in queryset_class.__mro__
            if issubclass(c, STIQuerySet) and c is not STIQuerySet
        ]
        check(
            f"{model.__name__} carries one discriminator layer, its own",
            layers == [queryset_class],
            f"{layers}",
        )
        check(
            f"{model.__name__}: every class on its queryset's MRO is immortal",
            all(is_immortal(c) for c in queryset_class.__mro__),
            f"{[c.__name__ for c in queryset_class.__mro__ if not is_immortal(c)]}",
        )
        check(
            f"{model.__name__}: the discriminator sits last before QuerySet",
            queryset_class.__mro__[-3:] == (STIQuerySet, QuerySet, object),
            f"{queryset_class.__mro__}",
        )
        key = model.objects._mixin_cache_key()
        row_type = model._meta.sti_type
        check(
            f"{model.__name__}'s cache key carries the mixins and its own type",
            key[:2] == ("sd", False)
            and key[2] == "t"
            and key[-3:] == ("sti", "type", row_type)
            and key.count("sti") == 1,
            f"{key}",
        )


def main() -> bool:
    test_the_hooks_carry_no_cells()
    test_each_child_carries_its_own_constants()
    test_every_compiled_query_carries_the_discriminator()
    test_a_callers_own_filters_survive_beside_it()
    test_two_children_do_not_share_a_cache_key()
    test_a_composed_child_is_shaped_and_pinned()
    return finish()


if __name__ == "__main__":
    run_main(main)
