"""JSON in and out, and the API serializer that shapes what goes out.

Every JSON request body is parsed once and every JSON response is dumped once,
by the native SIMD parser and writer; a REST list response then runs the
serializer's per-object plan once per row, which on a fifty-row page is fifty
calls before the dump. All three are pure per-call work with no state a thread
should have to share, so anything less than the control's curve here is a
finding rather than a property.

The serializer plan is the interesting one: ``_serialize_plan`` is a list of
closures baked at class creation and SHARED by every instance, so each field
access on the hot loop reads a shared closure. That is exactly the shape that
does not scale when it is wrong, which is why it is measured rather than
assumed.

Which is why the serializer is measured three ways rather than once. A curve
that does not scale says nothing about WHERE the sharing is until the sharing
is varied one axis at a time, and a serialize call has three candidate axes:
the row being serialized, the serializer instance doing it, and the class-level
plan both of them reach. ``serializer_serialize_one`` gives each thread its own
row and its own instance, so the only thing left shared is the plan and what
its closures hold — the platform's own residue, and the shape a REST handler
actually runs (a serializer built per request over a row fetched per request).
``serializer_serialize_one_own_row`` shares the instance and keeps the row per
thread; ``serializer_serialize_one_own_serializer`` shares the row and keeps
the instance per thread. Read against the first, each of those two prices one
axis, and a curve that only the shared-fixture variants lose is a property of
the benchmark's fixtures rather than of the platform.

There is a fourth axis, and it took the longest to find because it belongs to
the ROW rather than to anything the serializer owns: each getter asks
``isinstance(obj, dict)`` before it reads a field, because one serializer class
serializes both dict rows and model instances, and a False answer walks
``type(obj).__mro__`` — one shared tuple, per field, per row. In production
that class is a ``Model``, which the model metaclass now pins at class
creation, so the row class here is pinned too: a fixture that leaves it
ordinary measures a shape the platform no longer has.
``serializer_serialize_one_unpinned_row_class`` is the same six fields over an
unpinned twin, so the pair keeps the price of that pin visible rather than
baking it into a single verdict about "the serializer".
"""

from collections.abc import Callable
from dataclasses import dataclass

from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import own_bytes, own_float, own_str
from hyperdjango.immortal import pin_class
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.validation.core import BaseModel

_JSON_COVERS = ("hyperdjango/native/__init__.py",)
_SERIALIZER_COVERS = ("hyperdjango/serializers.py",)

# The shape a REST detail response carries: a handful of scalars, one nested
# object, one list. Small enough that per-call overhead is visible, which is
# the regime the per-request paths actually run in.
PAYLOAD = (
    '{"id":4271,"title":"The Dispossessed","author":{"id":12,"name":"Le Guin"},'
    '"price":14.99,"in_stock":true,"tags":["sf","classic"],"rating":null}'
)


@dataclass(slots=True)
class _Book:
    """A row-shaped object for the serializer to walk.

    PINNED below, because the production row is a ``Model`` and every model
    class is pinned by its metaclass. What the pin removes is the reference
    count on the ``__mro__`` that each getter's ``isinstance`` check walks.
    """

    id: int
    title: str
    price: float
    in_stock: bool
    author_name: str
    rating: float


@dataclass(slots=True)
class _UnpinnedBook:
    """The same row, left ordinary — the control for the pin."""

    id: int
    title: str
    price: float
    in_stock: bool
    author_name: str
    rating: float


pin_class(_Book)


class _BookSerializer(Serializer):
    id: int = SerializerField()
    title: str = SerializerField()
    price: float = SerializerField()
    in_stock: bool = SerializerField()
    author_name: str = SerializerField()
    rating: float = SerializerField()


def make_json_loads(_index: int) -> Callable[[int], None]:
    payload = own_str(PAYLOAD)
    loads = fast_json_loads

    def work(_i: int) -> None:
        loads(payload)

    return work


def make_json_dumps(_index: int) -> Callable[[int], None]:
    document = fast_json_loads(own_str(PAYLOAD))
    dumps = fast_json_dumps

    def work(_i: int) -> None:
        dumps(document)

    return work


def make_json_loads_bytes(_index: int) -> Callable[[int], None]:
    """The request-body shape: bytes off the wire, never a str."""
    payload = own_bytes(PAYLOAD.encode("utf-8"))
    loads = fast_json_loads

    def work(_i: int) -> None:
        loads(payload)

    return work


def _make_book() -> _Book:
    """One row-shaped object, with strings that are not the interned literals."""
    return _Book(
        id=4271,
        title=own_str("The Dispossessed"),
        price=14.99,
        in_stock=True,
        author_name=own_str("Le Guin"),
        rating=4.7,
    )


#: The row every thread serializes in the shared-row variant, and the instance
#: every thread serializes through in the shared-instance variant. Built at
#: import so they are one object for the whole sweep — which is the point of
#: those two rows — and deliberately NOT pinned: what they price is exactly the
#: reference count an ordinary shared object carries.
_SHARED_BOOK = _make_book()
_SHARED_SERIALIZER = _BookSerializer()


def make_serialize_one(_index: int) -> Callable[[int], None]:
    book = _make_book()
    serializer = _BookSerializer()  # this thread's own instance
    serialize = serializer._serialize_one

    def work(_i: int) -> None:
        serialize(book)

    return work


def make_serialize_one_unpinned_row_class(_index: int) -> Callable[[int], None]:
    """``serializer_serialize_one`` over a row whose class is NOT pinned.

    Everything else is identical — the thread owns its row and its serializer,
    and the plan is the same pinned plan. The only difference is the reference
    count on the tuple six isinstance checks walk per row, which is the whole
    gap between the two rows.
    """
    book = _UnpinnedBook(
        id=4271,
        title=own_str("The Dispossessed"),
        price=14.99,
        in_stock=True,
        author_name=own_str("Le Guin"),
        rating=4.7,
    )
    serializer = _BookSerializer()
    serialize = serializer._serialize_one

    def work(_i: int) -> None:
        serialize(book)

    return work


def make_serialize_one_own_row(_index: int) -> Callable[[int], None]:
    """Row per thread, one serializer instance for all of them."""
    book = _make_book()
    serialize = _SHARED_SERIALIZER._serialize_one

    def work(_i: int) -> None:
        serialize(book)

    return work


def make_serialize_one_own_serializer(_index: int) -> Callable[[int], None]:
    """Serializer per thread, one row for all of them."""
    book = _SHARED_BOOK
    serializer = _BookSerializer()
    serialize = serializer._serialize_one

    def work(_i: int) -> None:
        serialize(book)

    return work


def make_serialize_one_dict_row(_index: int) -> Callable[[int], None]:
    """The same plan over a dict row — what ``db.query`` hands a serializer.

    One serializer class serializes both shapes, so each getter asks
    ``isinstance(obj, dict)`` before it reads a field. A dict row answers that
    on the exact-type path; an instance answers it by walking its class's
    ``__mro__``, which is one shared tuple per field per row. The pair of rows
    is what makes that difference visible instead of being averaged into a
    single verdict about "the serializer".
    """
    row = {
        "id": 4271,
        "title": own_str("The Dispossessed"),
        "price": 14.99,
        "in_stock": True,
        "author_name": own_str("Le Guin"),
        "rating": 4.7,
    }
    serializer = _BookSerializer()
    serialize = serializer._serialize_one

    def work(_i: int) -> None:
        serialize(row)

    return work


@register
def _json_loads() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_loads_str",
        area="serialization",
        make_work=make_json_loads,
        description="native JSON parse of a 150-byte nested document (str)",
        covers=_JSON_COVERS,
    )


@register
def _json_loads_bytes() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_loads_bytes",
        area="serialization",
        make_work=make_json_loads_bytes,
        description="the same parse from bytes, the shape a request body has",
        covers=_JSON_COVERS,
    )


@register
def _json_dumps() -> ScalingWorkload:
    return ScalingWorkload(
        name="json_dumps",
        area="serialization",
        make_work=make_json_dumps,
        description="native JSON dump of that document back to a string",
        covers=_JSON_COVERS,
    )


@register
def _serialize_one() -> ScalingWorkload:
    return ScalingWorkload(
        name="serializer_serialize_one",
        area="serialization",
        make_work=make_serialize_one,
        description="six-field serializer plan over one row object",
        covers=_SERIALIZER_COVERS,
    )


@register
def _serialize_one_unpinned_row_class() -> ScalingWorkload:
    return ScalingWorkload(
        name="serializer_serialize_one_unpinned_row_class",
        area="serialization",
        make_work=make_serialize_one_unpinned_row_class,
        description="the same plan and row shape, row class left unpinned",
        covers=_SERIALIZER_COVERS,
        reference=(
            "The price of the class pin. Production rows are model classes the "
            "model metaclass pins, and this unpinned twin keeps the isinstance "
            "MRO walk that the pin removed visible."
        ),
    )


@register
def _serialize_one_own_row() -> ScalingWorkload:
    return ScalingWorkload(
        name="serializer_serialize_one_own_row",
        area="serialization",
        make_work=make_serialize_one_own_row,
        description="the same plan, row per thread, one shared serializer instance",
        covers=_SERIALIZER_COVERS,
        reference=(
            "A fixture that shares one unpinned serializer instance across "
            "threads; the platform builds a serializer per request "
            "(ViewSet.get_serializer), so the row prices sharing that "
            "instance rather than a path the platform runs."
        ),
    )


@register
def _serialize_one_own_serializer() -> ScalingWorkload:
    return ScalingWorkload(
        name="serializer_serialize_one_own_serializer",
        area="serialization",
        make_work=make_serialize_one_own_serializer,
        description="the same plan, serializer per thread, one shared row object",
        covers=_SERIALIZER_COVERS,
        reference=(
            "A fixture that shares one unpinned row object across threads; a "
            "fetched row belongs to its request, and the one place the platform "
            "hands every thread the same rows, a query-cache hit, has its own "
            "rows."
        ),
    )


@register
def _serialize_one_dict_row() -> ScalingWorkload:
    return ScalingWorkload(
        name="serializer_serialize_one_dict_row",
        area="serialization",
        make_work=make_serialize_one_dict_row,
        description="the same plan over a dict row instead of a row object",
        covers=_SERIALIZER_COVERS,
    )


# ── The other direction: a form post, where every value arrives as a string ──


class _FormPayload(BaseModel):
    """The shape an HTML form or a query string hands a handler.

    Four fields, one of each type the string coercion knows how to convert,
    so the coercion loop runs its whole ladder rather than one branch of it.
    """

    name: str
    age: int
    ratio: float
    active: bool


def make_model_validate_strings(_index: int) -> Callable[[int], None]:
    """``model_validate_strings(form)`` — a form body coerced and validated.

    Every field arrives as a string, which is what a form post or a query
    string is, and each is coerced to its declared type before validation
    runs. The payload dict and its values are this thread's own, as a request
    body is. Until this package the function reached ``typing`` and the
    settings module through import statements inside itself, and built a
    fresh unwrapping closure, on every call.
    """
    validate = _FormPayload.model_validate_strings
    payload = {
        "name": own_str("alice"),
        "age": own_str("37"),
        "ratio": own_str("0.75"),
        "active": own_str("yes"),
    }

    def work(_i: int) -> None:
        validate(payload)

    return work


@register
def _model_validate_strings() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_validate_strings",
        area="serialization",
        make_work=make_model_validate_strings,
        description="a four-field form body coerced from strings and validated",
        covers=("hyperdjango/validation/core/model.py",),
    )


def make_model_validate_typed(_index: int) -> Callable[[int], None]:
    """``model_validate(body)`` on the form model with the values already typed.

    The twin of ``model_validate_strings``: the same model, the same four
    fields, the values this thread's own — and no string coercion. When the
    two read alike the form row's cap is the validation, not the coercion.
    """
    validate = _FormPayload.model_validate
    payload = {
        "name": own_str("alice"),
        "age": 37,
        "ratio": own_float(0.75),
        "active": True,
    }

    def work(_i: int) -> None:
        validate(payload)

    return work


@register
def _model_validate_typed() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_validate_typed",
        area="serialization",
        make_work=make_model_validate_typed,
        description="the form model validated from already-typed values",
        reference=(
            "model_validate_strings' twin without the coercion, which splits "
            "that row's cap between the coercion and the validation"
        ),
        covers=("hyperdjango/validation/core/model.py",),
    )
