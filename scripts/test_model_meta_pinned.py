"""Every model's ``_meta`` and the tables it holds are pinned, and still answer the same.

# hyper-test: unit

Run: uv run hyper-test model_meta_pinned

What was wrong
--------------
``Model._meta`` is the ORM's per-query fan-out point. Compiling a SELECT reads
it for the table name and for the identity that goes into the compiled-SQL
cache key; ``filter()`` reads ``custom_field_columns`` once per call and
``column_names`` once per ``pk``-alias test; hydration reads
``custom_field_columns`` once per ROW of every result set; ``save()`` reads the
memoized write-SQL tables. It is one object per model, shared by all
twenty-four server threads.

The metaclass already pinned the model CLASS, its MRO and the constants in its
class body, but ``pin_class`` stops at instances by design — an arbitrary
object sitting in a class body is not necessarily process-lifetime — so the
``TableMeta`` instance and everything hanging off it stayed ordinary. On the
free-threaded interpreter every one of those reads is therefore a reference
count written to a cache line all twenty-four threads share, which is the
mechanism behind the ORM rows that sit near a sixth of this machine's control
curve.

Nothing about the lifetime was ever in doubt: a ``TableMeta`` is built inside
the metaclass, once, out of the class statement, and the model registry holds
the class for the life of the process. Pinning adds no lifetime. It removes
reference counting from the reads.

What this proves
----------------
Both halves, because either alone is a trap:

* the OBJECTS — for every model this file declares and for every model the
  platform itself registers, the ``TableMeta`` instance, its table name, its
  primary-key and auto-field names, its ``fields`` mapping and each
  ``FieldMeta`` in it, its ``custom_field_columns`` mapping and each custom
  field in it, its excluded-field and vector-column frozensets, its parents,
  index and unique-together lists, its two write-SQL memo dicts, and both
  memoized column tuples — answer ``is_immortal``. So does the meta of a model
  declared AFTER import, which is the shape a service's ``app.py`` produces,
  and so does the column tuple a model recomputes after
  ``invalidate_column_cache()``, which is the shape STI produces when it
  injects a discriminator into a parent that was already built.
* the ANSWERS are untouched: the table name, column tuples, writable columns,
  primary-key fields, composite-PK verdict, db-default columns, FK map and
  ``pk_where_clause`` of a fixed set of models read exactly as written down
  here; a model with a custom field still hydrates through ``from_record`` and
  ``from_partial_record`` to the Python-side value, which is the path the
  per-row gate added beside this pin runs on; and the compiled SQL of a filter
  over ``pk`` — the alias that reads ``column_names`` — is unchanged.

The strings this checks for immortality are read off a constructed
``TableMeta`` rather than spelled as literals, because a literal in module text
is already immortal as a code constant and asserting on one would pass with
every pin removed. The two column tuples are built by the property from
``fields.keys()``, so they are ordinary tuples until something pins them.

Reverting the fix fails this: replace ``hyperdjango/models.py``'s import of
``immortal`` / ``immortalize_values`` with identity and no-op stubs — which
reverts ``_pin_table_meta`` and the two property pins and nothing else — and
the object checks fail, each naming the table that is no longer pinned, while
every answer check stays green. That the answers do not move is the other half
of the proof: pinning is not allowed to change what the ORM computes.

Measured peak RSS: 121 MB. One interpreter, no threads, no database; the file
declares a dozen small models and reads their metadata.
"""

import enum
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Imported for their side effect: each module declares models of its own at
# import, so the registry sweep below runs over models this file did not write
# and cannot have pinned by hand. That is what proves the pin lives in the
# metaclass.
import hyperdjango.auth.db_sessions  # noqa: E402, F401
import hyperdjango.metering  # noqa: E402, F401
import hyperdjango.ratelimit  # noqa: E402, F401
import hyperdjango.timeline  # noqa: E402, F401
from hyperdjango.fields import ColorField, create_field  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model, TableMeta  # noqa: E402
from hyperdjango.query import _model_registry  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

WHY = (
    "every query reads it, so while it is an ordinary object each of those "
    "reads is a reference count all twenty-four request threads write to the "
    "same cache line"
)


class Priority(enum.IntEnum):
    LOW = 1
    HIGH = 2


class MetaPinAuthor(TimestampMixin, Model):
    class Meta:
        table = "mp_author"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=80)
    bio: str | None = Field(default=None)


class MetaPinBook(TimestampMixin, Model):
    class Meta:
        table = "mp_book"
        unique_together = [("title", "author_id")]

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    author_id: int = Field(foreign_key="mp_author", on_delete="CASCADE")
    priority: Priority = Field(default=Priority.LOW)
    secret: str = Field(default="", exclude=True)


class MetaPinSwatch(TimestampMixin, Model):
    """Carries a custom field, so ``custom_field_columns`` is not empty."""

    class Meta:
        table = "mp_swatch"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=40)
    shade: str = create_field(ColorField(), default="#000000")


class MetaPinSeat(TimestampMixin, Model):
    """A composite primary key, so ``pk_fields`` has more than one entry."""

    class Meta:
        table = "mp_seat"

    row: int = Field(primary_key=True)
    number: int = Field(primary_key=True)
    holder: str = Field(max_length=40, default="")


#: Every model this file declares, plus the ones the platform registers for
#: itself (sessions, RBAC, rate limits). The platform's own models are the more
#: interesting half: they are declared at import of modules this test does not
#: control, so they prove the pin is in the metaclass and not in this file.
def declared_models() -> tuple[type, ...]:
    return (MetaPinAuthor, MetaPinBook, MetaPinSwatch, MetaPinSeat)


def registry_models() -> tuple[type, ...]:
    return tuple(dict.fromkeys(_model_registry.values()))


# ---------------------------------------------------------------------------
# The objects
# ---------------------------------------------------------------------------


def _meta_tables(meta: TableMeta) -> tuple[tuple[str, object], ...]:
    """Every member of a ``TableMeta`` a request path reads, named.

    Read off the instance rather than spelled here, so a string that happens to
    be an interned code constant in this file cannot stand in for a pinned one.
    """
    return (
        ("the TableMeta itself", meta),
        ("table", meta.table),
        ("pk_field", meta.pk_field),
        ("fields", meta.fields),
        ("custom_field_columns", meta.custom_field_columns),
        ("sti_child_fields", meta.sti_child_fields),
        ("excluded_fields", meta.excluded_fields),
        ("vector_columns", meta.vector_columns),
        ("parents", meta.parents),
        ("indexes", meta.indexes),
        ("unique_together", meta.unique_together),
        ("_insert_sql_cache", meta._insert_sql_cache),
        ("_update_sql_cache", meta._update_sql_cache),
        ("column_names", meta.column_names),
        ("writable_columns", meta.writable_columns),
    )


def check_declared_models_are_pinned() -> None:
    for model in declared_models():
        meta = model._meta
        for label, obj in _meta_tables(meta):
            check(f"pinned: {model.__name__}._meta.{label}", is_immortal(obj), WHY)
        for name, field_meta in meta.fields.items():
            check(
                f"pinned: {model.__name__}._meta.fields[{name!r}]",
                is_immortal(field_meta),
                WHY,
            )
        for name, custom in meta.custom_field_columns.items():
            check(
                f"pinned: {model.__name__}._meta.custom_field_columns[{name!r}]",
                is_immortal(custom),
                WHY,
            )
        if meta.auto_field is not None:
            check(
                f"pinned: {model.__name__}._meta.auto_field",
                is_immortal(meta.auto_field),
                WHY,
            )


def check_every_registered_model_is_pinned() -> None:
    """Including the platform's own, which this file did not declare."""
    models = registry_models()
    check(
        "the model registry holds the platform's own models too",
        len(models) >= 8,
        f"only {len(models)} models registered; the sweep would prove little",
    )
    for model in models:
        meta = model._meta
        check(f"pinned: {model.__name__}._meta", is_immortal(meta), WHY)
        check(f"pinned: {model.__name__}._meta.table", is_immortal(meta.table), WHY)
        check(f"pinned: {model.__name__}._meta.fields", is_immortal(meta.fields), WHY)
        check(
            f"pinned: {model.__name__}._meta.column_names",
            is_immortal(meta.column_names),
            WHY,
        )
        check(
            f"pinned: {model.__name__}._meta.custom_field_columns",
            is_immortal(meta.custom_field_columns),
            WHY,
        )


def check_a_model_declared_after_import_is_pinned() -> None:
    """The shape a service's ``app.py`` produces: a model built at call time."""

    class MetaPinLateArrival(TimestampMixin, Model):
        class Meta:
            table = "mp_late"

        id: int = Field(primary_key=True, auto=True)
        note: str = Field(max_length=40)

    meta = MetaPinLateArrival._meta
    for label, obj in _meta_tables(meta):
        check(f"pinned (late model): _meta.{label}", is_immortal(obj), WHY)


def check_a_recomputed_column_tuple_is_pinned() -> None:
    """``invalidate_column_cache()`` drops the memo; the next one must be pinned.

    That call happens after a class statement has finished — STI injects a
    discriminator column into a parent that was already built — so a pin placed
    only in the metaclass would leave the replacement ordinary.
    """
    meta = MetaPinBook._meta
    first_columns = meta.column_names
    first_writable = meta.writable_columns
    meta.invalidate_column_cache()
    second_columns = meta.column_names
    second_writable = meta.writable_columns
    check(
        "the column memo really was recomputed",
        second_columns is not first_columns,
        "invalidate_column_cache() handed back the same object, so this "
        "check proves nothing about a recomputed tuple",
    )
    check(
        "pinned: the recomputed column_names",
        is_immortal(second_columns),
        WHY,
    )
    check(
        "pinned: the recomputed writable_columns",
        is_immortal(second_writable),
        WHY,
    )
    check(
        "the recomputed column_names is equal to the first",
        second_columns == first_columns,
        f"{second_columns!r} != {first_columns!r}",
    )
    check(
        "the recomputed writable_columns is equal to the first",
        second_writable == first_writable,
        f"{second_writable!r} != {first_writable!r}",
    )


def check_an_ordinary_tuple_is_not_immortal() -> None:
    """The probe itself has to be able to answer False, or it proves nothing."""
    built = tuple(["mp", "not", "pinned"])
    check(
        "is_immortal answers False for a freshly built tuple",
        not is_immortal(built),
        "is_immortal answered True for a tuple nothing pinned, so every "
        "pinned: check above is vacuous",
    )


# ---------------------------------------------------------------------------
# The answers
# ---------------------------------------------------------------------------


def check_metadata_answers_are_unchanged() -> None:
    expected: tuple[tuple[str, object, object], ...] = (
        ("Author.table", MetaPinAuthor._meta.table, "mp_author"),
        ("Author.pk_field", MetaPinAuthor._meta.pk_field, "id"),
        ("Author.auto_field", MetaPinAuthor._meta.auto_field, "id"),
        (
            "Author.column_names",
            MetaPinAuthor._meta.column_names,
            ("created_at", "updated_at", "id", "name", "bio"),
        ),
        (
            "Author.writable_columns",
            MetaPinAuthor._meta.writable_columns,
            ("created_at", "updated_at", "name", "bio"),
        ),
        ("Author.pk_fields", MetaPinAuthor._meta.pk_fields, ["id"]),
        ("Author.is_composite_pk", MetaPinAuthor._meta.is_composite_pk, False),
        ("Author.pk_where_clause", MetaPinAuthor._meta.pk_where_clause(), '"id" = $1'),
        ("Book.table", MetaPinBook._meta.table, "mp_book"),
        (
            "Book.unique_together",
            MetaPinBook._meta.unique_together,
            [("title", "author_id")],
        ),
        (
            "Book.excluded_fields",
            MetaPinBook._meta.excluded_fields,
            frozenset({"secret"}),
        ),
        (
            "Book.fk_fields",
            sorted(MetaPinBook._meta.get_fk_fields()),
            ["author_id"],
        ),
        (
            "Book.fk target",
            MetaPinBook._meta.fields["author_id"].foreign_key,
            "mp_author",
        ),
        ("Seat.pk_fields", MetaPinSeat._meta.pk_fields, ["row", "number"]),
        ("Seat.is_composite_pk", MetaPinSeat._meta.is_composite_pk, True),
        (
            "Seat.pk_where_clause",
            MetaPinSeat._meta.pk_where_clause(),
            '"row" = $1 AND "number" = $2',
        ),
        (
            "Swatch.custom_field_columns",
            sorted(MetaPinSwatch._meta.custom_field_columns),
            ["shade"],
        ),
        (
            "Swatch.db_default_columns",
            MetaPinSwatch._meta.db_default_columns,
            frozenset({"created_at", "updated_at"}),
        ),
    )
    for label, got, want in expected:
        check(f"answer: {label}", got == want, f"got {got!r}, expected {want!r}")


def check_custom_field_hydration_still_runs() -> None:
    """The per-row gate added beside the pin must not skip a model that has one.

    ``from_record`` now tests the mapping before iterating it. A model with no
    custom column must skip the loop; a model with one must still translate.
    """
    swatch = MetaPinSwatch.from_record(
        {
            "id": 1,
            "label": "ink",
            "shade": "#1133ff",
            "created_at": None,
            "updated_at": None,
        }
    )
    check(
        "answer: from_record translated the custom column",
        swatch.shade == "#1133ff",
        f"got {swatch.shade!r}",
    )
    plain = MetaPinAuthor.from_record(
        {"id": 3, "name": "ada", "bio": None, "created_at": None, "updated_at": None}
    )
    check(
        "answer: from_record on a model with no custom column is unchanged",
        (plain.id, plain.name, plain.bio) == (3, "ada", None),
        f"got {(plain.id, plain.name, plain.bio)!r}",
    )
    partial = MetaPinSwatch.from_partial_record(
        {"id": 2, "shade": "#00ff00"},
        MetaPinSwatch.objects.only("id", "shade")._deferred_spec(),
    )
    check(
        "answer: from_partial_record translated the custom column",
        partial.shade == "#00ff00",
        f"got {partial.shade!r}",
    )


def check_pk_alias_compiles_the_same() -> None:
    """``pk=`` is the filter that reads ``column_names`` off the pinned meta."""
    single = MetaPinAuthor.objects.filter(pk=7).to_sql()
    check(
        "answer: pk= resolved to the primary-key column",
        '"id" = $1' in single.sql and single.params == [7],
        f"got {single.sql!r} {single.params!r}",
    )
    composite = MetaPinSeat.objects.filter(pk=(3, 4)).to_sql()
    check(
        "answer: a composite pk= expanded to both members",
        '"row" = $1' in composite.sql
        and '"number" = $2' in composite.sql
        and composite.params == [3, 4],
        f"got {composite.sql!r} {composite.params!r}",
    )


def main() -> bool:
    print("=" * 70)
    print("Model._meta and the tables it holds are pinned; the answers hold")
    print("=" * 70)
    check_declared_models_are_pinned()
    check_every_registered_model_is_pinned()
    check_a_model_declared_after_import_is_pinned()
    check_a_recomputed_column_tuple_is_pinned()
    check_an_ordinary_tuple_is_not_immortal()
    check_metadata_answers_are_unchanged()
    check_custom_field_hydration_still_runs()
    check_pk_alias_compiles_the_same()
    return finish()


if __name__ == "__main__":
    run_main(main)
