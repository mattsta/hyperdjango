"""A serializer's native SELECT plan is built, or the fault is reported.

``ModelSerializerMeta`` precomputes the column list that lets the REST views
render a page straight from the PostgreSQL wire instead of hydrating models and
serializing them in Python. Building it asks the model for each column's SQL
type, and the whole list is discarded when any column's type is one the native
renderer spells differently — a NUMERIC, a timestamp, a JSONB.

That call used to sit inside a catch-all that treated ANY exception the same
way as an unsupported type: discard the plan and fall back. But asking a model
for a column's SQL type is not an operation that fails. It answers from the
model's own ``_meta`` and annotations, both of which the metaclass has already
built by the time a serializer can name the model. So the catch-all had no real
failure to catch — what it actually caught were hand-written test stand-ins
missing a piece of ``TableMeta``, which it silently turned into "this serializer
does not get the fast path". A performance test written to measure the native
plan measured the Python path instead and passed.

Now the call stands on its own. A model that can answer says so, and its
serializer carries the full plan; a stand-in that cannot answer raises where it
is written, instead of leaving a serializer that quietly renders the slow way.

Run: uv run hyper-test native_select_plan_faults
"""

# hyper-test: unit

from __future__ import annotations

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, FieldMeta, Model
from hyperdjango.rest import ModelSerializer
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.tablemeta import ColumnSpec, model_double


class Widget(TimestampMixin, Model):
    """A model whose every serialized column renders natively."""

    class Meta:
        table = "native_plan_widgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    slots: int = Field(default=0)


class WidgetSerializer(ModelSerializer):
    class Meta:
        model = Widget
        fields = ["id", "name", "slots"]


def test_a_model_that_answers_gets_its_plan() -> None:
    """The outcome the catch-all could destroy without a word."""
    plan = WidgetSerializer._native_select_columns
    check(
        "an identity serializer over native-safe columns has a plan",
        plan is not None,
        f"plan={plan!r}",
    )
    check(
        "and the plan names every column, in order",
        plan == [("id", "id"), ("name", "name"), ("slots", "slots")],
        f"plan={plan!r}",
    )


def test_a_double_carrying_real_metadata_also_gets_one() -> None:
    """A model double built on the real TableMeta is a model, for this purpose."""
    double = model_double(
        "DoubleWidget",
        "native_plan_doubles",
        [
            ColumnSpec("id", int, primary_key=True, auto=True),
            ColumnSpec("name", str),
        ],
    )

    class DoubleSerializer(ModelSerializer):
        class Meta:
            model = double
            fields = ["id", "name"]

    check(
        "the double's serializer gets the same plan a model would",
        DoubleSerializer._native_select_columns == [("id", "id"), ("name", "name")],
        f"plan={DoubleSerializer._native_select_columns!r}",
    )


def test_a_model_that_cannot_answer_is_reported() -> None:
    """A stand-in missing its metadata is a fault, not a silent slow path."""

    class HalfBuiltMeta:
        """Everything the serializer reads except what decides a column's type.

        This is the shape hand-written stand-ins had: a class carrying the
        handful of TableMeta attributes the code under test happened to read at
        the time it was written, and nothing that has been added to the real
        dataclass since.
        """

        table = "native_plan_half_built"
        pk_field = "id"
        fields = {
            "id": FieldMeta(name="id", primary_key=True, auto=True),
            "name": FieldMeta(name="name"),
        }

    # Everything a model class carries besides its metadata — the compiled
    # field table the serializer validates through included — comes from the
    # shared double; its real ``_meta`` is then replaced by the hand-written
    # one, so the one piece missing is what that copy never declared.
    HalfBuilt = model_double(
        "HalfBuilt",
        "native_plan_half_built",
        [
            ColumnSpec("id", int, primary_key=True, auto=True),
            ColumnSpec("name", str),
        ],
    )
    HalfBuilt._meta = HalfBuiltMeta()

    reported = ""
    plan_built = False
    try:

        class HalfBuiltSerializer(ModelSerializer):
            class Meta:
                model = HalfBuilt
                fields = ["id", "name"]

        plan_built = True
        silent_plan = HalfBuiltSerializer._native_select_columns
    except AttributeError as exc:
        reported = str(exc)
        silent_plan = None

    check(
        "a model that cannot say what its column is does not build a serializer",
        not plan_built,
        f"it built one, with plan={silent_plan!r} — the fault was swallowed",
    )
    check(
        "and the report names the metadata that is missing",
        "custom_field_columns" in reported,
        f"reported={reported!r}",
    )


def main() -> bool:
    print("\n── a model that answers ──")
    test_a_model_that_answers_gets_its_plan()
    test_a_double_carrying_real_metadata_also_gets_one()

    print("\n── a model that cannot ──")
    test_a_model_that_cannot_answer_is_reported()
    return finish()


if __name__ == "__main__":
    run_main(main)
