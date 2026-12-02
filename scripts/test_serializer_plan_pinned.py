"""
A serializer's plan is pinned when the class is created, and still serializes the same.

# hyper-test: unit

Run: uv run hyper-test serializer_plan_pinned

What was wrong
--------------
``Serializer._serialize_one`` walks ``_serialize_plan`` — a list of
``(field_name, getter)`` tuples baked once at class creation and shared by every
instance on every thread — and writes one dict entry per field. On free-threaded
3.14 each of those reads is a reference count all twenty-four request threads
contend for: one for the list, one for every tuple, one for every getter, and
one more for every value a getter's closure loads. The scaling ledger measured
what that costs: a six-field serialize reached 0.60x across twenty-four threads
against a control that reached 6.00x — ten per cent of the machine — and lost
throughput as threads were added.

Nothing about the plan needs to be reference-counted. A serializer class is
process-lifetime by construction: it is a ``class`` statement in module text, or
a nested serializer the ModelSerializer metaclass generates while building one.
A serializer class created per request would rebuild the plan, the
compute-method cache and the flat encoder on every request, which is a bug on
its own terms — so the set pinned here is bounded by the program's text, which
is the condition ``hyperdjango.immortal`` requires.

What this proves
----------------
Outcomes a caller can observe, on both class-creation paths:

* After a plain ``Serializer`` subclass is created, the plan list, each tuple in
  it, each field name, each getter and everything the getters bake in — the
  source string, the default, a dotted path's pre-split ``parts`` and their
  members, a nested serializer class, a compute method — answer ``is_immortal``
  True, as do the field, compute-method, typed-field and relational-field
  tables and the compiled flat encoder with the defaults its generated code
  loads by name.
* The same holds for a ``ModelSerializer`` subclass, whose fields are injected
  by a SECOND metaclass after the first one has already built and pinned a
  plan. That plan is discarded and rebuilt, so the rebuild has to pin too, and
  the check names the model's own columns to prove it is the rebuilt plan being
  inspected rather than the first one.
* A field name that is NOT a literal in module text is pinned. Literals and
  identifiers are already immortal as code constants, so a test built only from
  them would pass with the pins removed; the dynamic class here names its field
  with a computed string and asserts it was ordinary before class creation.
* Serialized output is unchanged — flat passthrough, dotted source, computed
  method field, nested serializer, ``many=True``, dict input and object input,
  a missing attribute falling back to its default, and ``None``.
* A subclass created LATER, after everything else in the process has been
  built, is pinned the same way; pinning is a property of class creation and
  not of import order.

Reverting the fix fails this: drop the ``pin_serializer_class`` calls from
``SerializerMeta.__new__`` and ``ModelSerializerMeta.__new__`` and every
immortality check fails — the plan, the tuples, the computed name, the getters
and the closure values — while the output-parity checks keep passing, which is
the point of having both halves.

Measured peak RSS: 58 MB (one interpreter, a handful of classes, no threads).
"""

from types import FunctionType

from hyperdjango.immortal import is_immortal
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.rest import ModelSerializer
from hyperdjango.serializers import (
    Serializer,
    SerializerField,
    SerializerMeta,
    build_serialize_plan,
)
from hyperdjango.testkit import check, finish, run_main


def fresh(text: str) -> str:
    """A string equal to ``text`` that is not the interned literal.

    Interning makes every identifier in module text immortal before this file
    runs, so a check built on one would pass with the pins removed.
    """
    return "".join([text[:1], text[1:]])


class AuthorSerializer(Serializer):
    """The nested half — a class the outer plan bakes into a getter."""

    id: int = SerializerField()
    name: str = SerializerField()


class BookSerializer(Serializer):
    """Every getter shape the plan builder can produce, in one class."""

    id: int = SerializerField()
    title: str = SerializerField()
    pages: int = SerializerField(default=0)
    author: AuthorSerializer = SerializerField(read_only=True)
    city: str = SerializerField(source="publisher.city")
    slug: str = SerializerField(read_only=True)
    secret: str = SerializerField(write_only=True)

    def get_slug(self, obj):
        return f"{self._get_attr(obj, 'id')}-{self._get_attr(obj, 'title')}"


class FlatSerializer(Serializer):
    """Pure passthrough, so the class carries a compiled flat encoder."""

    id: int = SerializerField()
    title: str = SerializerField()


class FlatWithDefaults(Serializer):
    """A flat serializer with a defaulted field and a keyword-named source."""

    id: int = SerializerField()
    pages: int = SerializerField(default=0)
    origin: str = SerializerField(source="from", default="?")


class _Row:
    """A row object whose attributes the flat encoder reads."""

    def __init__(self, row_id: int, pages: int | None) -> None:
        self.id = row_id
        if pages is not None:
            self.pages = pages


class Publisher:
    """An attribute-style nested value, so dotted resolution is not all dicts."""

    def __init__(self, city: str) -> None:
        self.city = city


class Book:
    """A row-shaped object with no ``pages``, so a default has to be used."""

    def __init__(self, book_id: int, title: str, city: str) -> None:
        self.id = book_id
        self.title = title
        self.publisher = Publisher(city)
        self.author = {"id": 7, "name": "Le Guin", "extra": "dropped"}
        self.secret = "never-serialized"


class Catalogue(TimestampMixin, Model):
    """A real model, so the ModelSerializer path is the real one."""

    class Meta:
        table = "test_serializer_plan_pinned_catalogue"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    copies: int = Field(default=0)


class CatalogueSerializer(ModelSerializer):
    """Fields injected by the second metaclass, after the first built a plan."""

    class Meta:
        model = Catalogue
        fields = "__all__"


def _getter_values(getter: FunctionType, depth: int = 0) -> list[tuple[str, object]]:
    """Every value one plan getter bakes into its closure, wrappers included."""
    values: list[tuple[str, object]] = []
    if depth > 4:
        return values
    for cell, name in zip(
        getter.__closure__ or (), getter.__code__.co_freevars, strict=True
    ):
        value = cell.cell_contents
        values.append((name, value))
        if isinstance(value, tuple):
            values.extend((f"{name}[]", member) for member in value)
        elif isinstance(value, FunctionType):
            values.extend(_getter_values(value, depth + 1))
    return values


def check_plan_is_pinned(label: str, cls: type) -> None:
    """Every object the serialize loop reads off ``cls`` is immortal."""
    plan = cls._serialize_plan
    check(f"{label}: the plan list is pinned", is_immortal(plan), f"{cls.__name__}")
    check(f"{label}: the plan is not empty", len(plan) > 0, f"{len(plan)} fields")
    for field_name, getter in plan:
        entry = plan[[name for name, _ in plan].index(field_name)]
        check(f"{label}: {field_name} tuple is pinned", is_immortal(entry))
        check(f"{label}: {field_name} name is pinned", is_immortal(field_name))
        check(f"{label}: {field_name} getter is pinned", is_immortal(getter))
        for cell_name, value in _getter_values(getter):
            check(
                f"{label}: {field_name} closure {cell_name} is pinned",
                is_immortal(value),
                f"{type(value).__name__}",
            )

    for table_name in (
        "_serializer_fields",
        "_compute_method_cache",
        "_typed_fields",
        "_relational_fields",
    ):
        table = cls.__dict__[table_name]
        check(f"{label}: {table_name} is pinned", is_immortal(table))
        for key, value in table.items():
            check(
                f"{label}: {table_name}[{key}] is pinned",
                is_immortal(value),
                f"{type(value).__name__}",
            )

    stored = cls.__dict__["_flat_encoder"]
    if stored is not None:
        check(f"{label}: the stored flat encoder is pinned", is_immortal(stored))
        encoder = cls._flat_encoder
        check(f"{label}: the flat encoder function is pinned", is_immortal(encoder))
        check(
            f"{label}: the flat encoder's namespace is pinned",
            is_immortal(encoder.__globals__),
        )
        for name, value in encoder.__globals__.items():
            check(
                f"{label}: flat encoder global {name} is pinned",
                is_immortal(value),
                f"{type(value).__name__}",
            )


def test_plain_serializer_class_is_pinned() -> None:
    """Every getter shape a plan can hold, pinned with what it closes over."""
    print("\n=== plain Serializer subclass ===")
    check_plan_is_pinned("plain", BookSerializer)
    check_plan_is_pinned("nested", AuthorSerializer)
    check_plan_is_pinned("flat", FlatSerializer)
    check(
        "a flat serializer really does carry a compiled encoder",
        FlatSerializer.__dict__["_flat_encoder"] is not None,
    )
    check(
        "a serializer with a dotted/nested/computed field has no flat encoder",
        BookSerializer.__dict__["_flat_encoder"] is None,
    )
    names = [name for name, _ in BookSerializer._serialize_plan]
    check(
        "the write_only field is absent from the plan",
        "secret" not in names,
        f"{names}",
    )
    check(
        "the nested serializer class itself is pinned",
        is_immortal(AuthorSerializer),
    )


def test_model_serializer_rebuilt_plan_is_pinned() -> None:
    """The plan the SECOND metaclass builds is the one that must be pinned."""
    print("\n=== ModelSerializer subclass (fields injected late) ===")
    names = [name for name, _ in CatalogueSerializer._serialize_plan]
    check(
        "the plan carries the model's own columns",
        {"id", "title", "copies"} <= set(names),
        f"{names}",
    )
    check(
        "and the mixin's columns, which only the rebuild adds",
        {"created_at", "updated_at"} <= set(names),
        f"{names}",
    )
    check_plan_is_pinned("model", CatalogueSerializer)


def test_a_computed_field_name_is_pinned() -> None:
    """A name that is not a literal in module text was ordinary, and is not now."""
    print("\n=== a field name that is not a code constant ===")
    name = fresh("shipping_city")
    source = fresh("publisher.city")
    check("the computed name starts out ordinary", not is_immortal(name))
    check("the computed source starts out ordinary", not is_immortal(source))

    dynamic = SerializerMeta(
        "DynamicSerializer",
        (Serializer,),
        {"__annotations__": {name: str}, name: SerializerField(source=source)},
    )

    plan_name, getter = dynamic._serialize_plan[0]
    check(
        "the plan holds that very string, not a copy",
        plan_name is name,
        f"{plan_name!r}",
    )
    check("and it is pinned now", is_immortal(plan_name))
    check_plan_is_pinned("dynamic", dynamic)
    check(
        "the dotted source's split parts are pinned",
        all(
            is_immortal(part)
            for _, part in _getter_values(getter)
            if isinstance(part, str)
        ),
        f"{_getter_values(getter)}",
    )
    check(
        "and it still serializes",
        dynamic(obj={"publisher": {"city": "Lisbon"}}).data == {name: "Lisbon"},
        f"{dynamic(obj={'publisher': {'city': 'Lisbon'}}).data}",
    )


def test_serialized_output_is_unchanged() -> None:
    """Pinning changes what a read COSTS, never what it answers."""
    print("\n=== output parity ===")
    book = Book(book_id=3, title="The Dispossessed", city="Lisbon")
    data = BookSerializer(obj=book).data
    check("passthrough field", data["id"] == 3, f"{data}")
    check("missing attribute falls back to its default", data["pages"] == 0, f"{data}")
    check("dotted source through an attribute", data["city"] == "Lisbon", f"{data}")
    check(
        "computed method field",
        data["slug"] == "3-The Dispossessed",
        f"{data}",
    )
    check(
        "nested serializer emits only its own fields",
        data["author"] == {"id": 7, "name": "Le Guin"},
        f"{data}",
    )
    check("write_only field is absent", "secret" not in data, f"{data}")

    as_dict = BookSerializer(
        obj={
            "id": 3,
            "title": "The Dispossessed",
            "publisher": {"city": "Lisbon"},
            "author": {"id": 7, "name": "Le Guin"},
        }
    ).data
    check(
        "a dict row serializes the same as an object row",
        as_dict == data,
        f"{as_dict}",
    )

    many = FlatSerializer(
        obj=[{"id": 1, "title": "a"}, {"id": 2, "title": "b"}], many=True
    ).data
    check(
        "many=True through the flat encoder",
        many == [{"id": 1, "title": "a"}, {"id": 2, "title": "b"}],
        f"{many}",
    )
    check(
        "the flat encoder and the plan loop agree",
        FlatSerializer(obj={"id": 1, "title": "a"}).data
        == FlatSerializer()._serialize_one({"id": 1, "title": "a"}),
    )
    check("a None object serializes to {}", FlatSerializer(obj=None).data == {})

    row = Catalogue(id=5, title="Anathem", copies=2)
    model_data = CatalogueSerializer(obj=row).data
    check(
        "the ModelSerializer emits the model's columns",
        model_data["id"] == 5 and model_data["title"] == "Anathem",
        f"{model_data}",
    )


def test_a_later_subclass_is_pinned_too() -> None:
    """Pinning belongs to class creation, not to import order."""
    print("\n=== a subclass created after everything else ===")

    class LateSerializer(BookSerializer):
        extra: str = SerializerField(default="")

    check(
        "the late subclass has its own plan",
        LateSerializer._serialize_plan is not BookSerializer._serialize_plan,
    )
    check(
        "which carries the inherited fields and the new one",
        "extra" in [name for name, _ in LateSerializer._serialize_plan]
        and "title" in [name for name, _ in LateSerializer._serialize_plan],
    )
    check_plan_is_pinned("late", LateSerializer)


def test_a_rebuilt_plan_is_ordinary_until_it_is_pinned() -> None:
    """The contract the docstring states, asserted rather than assumed.

    ``build_serialize_plan`` is a pure builder: it makes a new list, new tuples
    and new closures every time. That is what makes the pin a separate call at
    the end of class creation, and what a third-party metaclass rebuilding a
    plan has to know — so the fact is asserted here rather than left to a
    reader of the docstring.
    """
    print("\n=== a fresh plan is ordinary ===")
    rebuilt = build_serialize_plan(FlatSerializer)
    check(
        "a rebuilt plan is a different list",
        rebuilt is not FlatSerializer._serialize_plan,
    )
    check("and it is NOT pinned", not is_immortal(rebuilt))
    check(
        "nor are its tuples",
        not any(is_immortal(entry) for entry in rebuilt),
        f"{rebuilt}",
    )
    check(
        "while the class's own plan still is",
        is_immortal(FlatSerializer._serialize_plan),
    )


def test_the_flat_encoder_reads_attributes_and_keeps_defaults() -> None:
    """The object branch loads each field directly; a row missing one still
    gets that field's default, and a source no attribute syntax can name
    (a keyword) is read through getattr."""
    encoder = FlatWithDefaults._flat_encoder
    check("the defaulted serializer is still flat", encoder is not None)
    full = _Row(1, 312)
    vars(full)["from"] = (
        "Lisbon"  # dynamic-attr: `from` is a keyword, no attribute syntax names it
    )
    check(
        "a row with every field encodes them all",
        encoder(full) == {"id": 1, "pages": 312, "origin": "Lisbon"},
        str(encoder(full)),
    )
    partial = _Row(2, None)
    check(
        "a row missing fields gets their defaults",
        encoder(partial) == {"id": 2, "pages": 0, "origin": "?"},
        str(encoder(partial)),
    )
    check(
        "a mapping still encodes through .get",
        encoder({"id": 3}) == {"id": 3, "pages": 0, "origin": "?"},
        str(encoder({"id": 3})),
    )


def main() -> bool:
    print("=" * 70)
    print("Serializer plan pinning")
    print("=" * 70)
    test_plain_serializer_class_is_pinned()
    test_model_serializer_rebuilt_plan_is_pinned()
    test_a_computed_field_name_is_pinned()
    test_serialized_output_is_unchanged()
    test_the_flat_encoder_reads_attributes_and_keeps_defaults()
    test_a_later_subclass_is_pinned_too()
    test_a_rebuilt_plan_is_ordinary_until_it_is_pinned()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
