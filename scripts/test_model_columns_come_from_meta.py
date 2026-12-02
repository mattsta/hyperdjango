"""What a model's columns are, and what type each one was declared as.

A model is written with annotations, and the metaclass turns them into columns
by applying rules: a ClassVar is typed class state and gets no column, a
many-to-many is a junction table and gets no column, a leading underscore is not
a field. ``_meta.fields`` is the result of applying those rules, and it is the
platform's answer to "what are this model's columns".

Four readers answered it themselves instead, each with its own version of the
rules and each with a different gap.

The admin enumerated the annotations and asked ``_meta`` about each one, with no
ClassVar rule at all. When the tenancy mixin started declaring its tenant kind
as a ClassVar, the admin rendered a form field for it, posted it back and tried
to write it: every tenant edit and every save-as answered 400.

The other three read the model's OWN ``__annotations__``, which do not include
what an abstract parent declared. A column contributed by a mixin therefore had
no annotation at all, and each reader fell back to its own idea of "then it must
be text": ModelForm built a text input for an inherited money column, the REST
ModelSerializer typed it as a string, and the fixture loader passed it through
unconverted.

All four read the two shared answers now — ``_meta.fields`` for the columns and
``models.declared_annotations`` for a column's declared type. This test drives a
model that has both problems at once: a ClassVar that is not a column, and a
money column inherited from an abstract parent. Reverting any one reader leaves
either the ClassVar showing up where it is not a column, or the inherited column
typed as text.

Run: uv run hyper-test model_columns_come_from_meta
"""

# hyper-test: unit
#
# No ``from __future__ import annotations`` here on purpose: under PEP 563 every
# annotation in this file would arrive as a string, and the question under test
# is what the readers do with the declared TYPE.

from datetime import datetime
from decimal import Decimal
from typing import ClassVar

from hyperdjango.admin.fields import _introspect_model
from hyperdjango.forms import DecimalField, ModelForm
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, declared_annotations
from hyperdjango.rest import ModelSerializer
from hyperdjango.testkit import check, finish, run_main


class Priced(Model):
    """An abstract parent contributing a column, the way a mixin does."""

    class Meta:
        abstract = True

    price: Decimal = Field(default=Decimal(0), max_digits=12, decimal_places=2)


class Gadget(Priced, TimestampMixin, Model):
    """A model with an inherited column and a ClassVar that is not one."""

    class Meta:
        table = "meta_columns_gadgets"

    # Typed class state: shared by every instance, never per-row, never a column.
    kind: ClassVar[str] = "gadget"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


class GadgetSerializer(ModelSerializer):
    class Meta:
        model = Gadget
        fields = "__all__"


class GadgetForm(ModelForm):
    class Meta:
        model = Gadget
        fields = ["name", "price"]


def test_the_metaclass_is_the_authority() -> None:
    """The premise: the ClassVar is not a column and the inherited one is."""
    columns = set(Gadget._meta.fields)
    check(
        "the inherited column is a column",
        "price" in columns,
        f"columns={sorted(columns)}",
    )
    check(
        "the ClassVar is not",
        "kind" not in columns,
        f"columns={sorted(columns)}",
    )
    check(
        "and the inherited column's declared type is readable by name",
        declared_annotations(Gadget).get("price") is Decimal,
        f"got {declared_annotations(Gadget).get('price')!r}",
    )


def test_the_admin_offers_exactly_the_columns() -> None:
    fields = _introspect_model(Gadget)
    names = [f.name for f in fields]
    check(
        "the admin offers a field for every column",
        set(names) == set(Gadget._meta.fields),
        f"admin={sorted(names)} columns={sorted(Gadget._meta.fields)}",
    )
    check(
        "and none for the ClassVar",
        "kind" not in names,
        f"admin={names}",
    )
    by_name = {f.name: f for f in fields}
    check(
        "the inherited money column is typed as money, not text",
        by_name["price"].python_type is Decimal,
        f"got {by_name['price'].python_type!r}",
    )
    check(
        "and the inherited timestamp as a timestamp",
        by_name["created_at"].python_type == (datetime | None),
        f"got {by_name['created_at'].python_type!r}",
    )


def test_the_form_builds_the_right_widget_for_an_inherited_column() -> None:
    price_field = GadgetForm._declared_fields["price"]
    check(
        "an inherited money column gets a decimal field, not a text input",
        isinstance(price_field, DecimalField),
        f"got {type(price_field).__name__}",
    )
    check(
        "and the ClassVar is not a form field",
        "kind" not in GadgetForm._declared_fields,
        f"fields={sorted(GadgetForm._declared_fields)}",
    )


def test_the_serializer_types_an_inherited_column() -> None:
    fields = GadgetSerializer._serializer_fields
    check(
        "an inherited money column is typed as Decimal, not str",
        fields["price"].field_type is Decimal,
        f"got {fields['price'].field_type!r}",
    )
    check(
        "the ClassVar is not a serializer field",
        "kind" not in fields,
        f"fields={sorted(fields)}",
    )


def main() -> bool:
    print("\n── what the metaclass decided ──")
    test_the_metaclass_is_the_authority()

    print("\n── and what every reader of it says ──")
    test_the_admin_offers_exactly_the_columns()
    test_the_form_builds_the_right_widget_for_an_inherited_column()
    test_the_serializer_types_an_inherited_column()
    return finish()


if __name__ == "__main__":
    run_main(main)
