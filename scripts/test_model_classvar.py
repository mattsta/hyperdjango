"""A ClassVar is not a column, and not a field, anywhere in the model layer.

The model metaclass built a column out of every annotation whose name did not
start with an underscore. The only exemption was a ManyToManyField, tested by
the type of the class attribute — so ``ClassVar`` itself meant nothing. A model
that wrote down a shared constant the way the language provides for,
``kind: ClassVar[str] = "article"``, got a column named ``kind`` in its DDL, a
key in every ``to_dict()``, and an instance attribute assigned from the class
default; a mixin that did it — ``TenantMixin.tenant_kind`` — put that column on
every tenant-scoped table in the system. The workaround in circulation was to
drop the annotation, which is exactly the information the annotation exists to
carry.

The quieter half was worse than a spare column. The documented many-to-many
idiom IS ``tags: ClassVar = ManyToManyField(Tag)``, and the exemption that
saved it from becoming a column did not save it from becoming a FIELD: the
validation compiler saw a non-underscore annotation, gave it a FieldInfo whose
default was the descriptor object, and the generated ``__init__`` assigned that
default into the instance dict. ``ManyToManyField`` is a non-data descriptor, so
an instance attribute of the same name shadows it — and ``article.tags`` on a
CONSTRUCTED article was the ManyToManyField rather than the M2MManager it
descends to. ``await article.tags.add(tag)``, the first line of that feature's
own documentation, raised AttributeError on any instance that had not come back
out of a row. Nothing tested it, because a model read from the database never
runs ``__init__`` and its ``tags`` worked.

The fix reads ``ClassVar`` in one place, ``is_classvar_annotation``, and every
layer that turns annotations into something consults it: the validation
compiler that turns them into fields, all three ORM metaclass branches
(abstract, concrete, STI) that turn them into columns, and the migration
extractor's MRO annotation walk. Both forms are handled — the evaluated
``ClassVar[T]`` and the source text a module using future annotations leaves
behind.

The checks assert what a caller gets: the DDL a model generates, the keys of
``to_dict()``, the columns of ``_meta``, the value read off the class and off an
instance, and the type of the M2M attribute on a constructed object — the case
that was broken and silent. Two checks assert that the fast hydration path is
not the price: a ClassVar is absent from the field list, so nothing about the
row loop changes.

With the metaclass and compiler skips reverted, the ClassVar becomes a column
in the DDL and a key in to_dict, and the M2M attribute on a constructed
instance is the descriptor again.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.admin.fields import _introspect_model
from hyperdjango.database import get_db
from hyperdjango.migrations import ModelExtractor
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    M2MManager,
    ManyToManyField,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import check, finish, run_main

_TABLE = "probe_classvar_article"
_TAG_TABLE = "probe_classvar_tag"


class Stamped(TimestampMixin, Model):
    """An abstract mixin that declares one column and one shared constant.

    The mixin is where this cost the most: its ClassVar became a column on every
    table that inherited it, so one wrong annotation was as wide as the mixin.
    """

    class Meta:
        abstract = True

    origin: str = Field(max_length=32, default="unknown")
    layer_name: ClassVar[str] = "stamped"


class Tag(Stamped):
    class Meta:
        table = _TAG_TABLE

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=32)


class Article(Stamped):
    """A concrete model carrying every shape of the annotation at once."""

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=64)
    kind: ClassVar[str] = "article"
    routing_key: ClassVar[tuple[str, ...]] = ("articles", "content")
    tags: ClassVar = ManyToManyField(Tag)


class Note(Article):
    """An STI child, whose own annotation walk is a separate code path."""

    class Meta:
        sti = True
        sti_type = "note"

    body: str = Field(default="")
    kind: ClassVar[str] = "note"


class Draft(Article):
    """A proxy, which declares no columns of its own but must not gain one."""

    class Meta:
        proxy = True


def _extracted_columns(model_cls) -> frozenset[str] | str:
    """The migration extractor's columns, or why it could not produce them.

    A column the extractor should never have been handed can also be one it
    cannot type: it reads a declaration's ``vector_dimensions`` directly, and a
    ClassVar's "declaration" is the plain value assigned to it. That is a
    failure of the walk that offered it the name, so it is reported as the
    failing check it is rather than as a stopped file.
    """
    try:
        return frozenset(ModelExtractor.extract(model_cls).columns)
    except AttributeError as exc:
        return f"<the extractor could not type a column: {exc}>"


def test_a_classvar_is_not_a_column() -> None:
    """Not in _meta, not in the DDL, and not in either DDL generator."""
    for model, label in ((Article, "concrete"), (Note, "sti"), (Draft, "proxy")):
        columns = set(model._meta.fields)
        check(
            f"{label}.no ClassVar is a column of _meta",
            columns.isdisjoint({"kind", "routing_key", "tags", "layer_name"}),
            repr(sorted(columns)),
        )
        check(
            f"{label}.the ordinary columns are still there",
            {"id", "title", "origin"} <= columns,
            repr(sorted(columns)),
        )

    # Every column name in the DDL is quoted by sqlident.qi, so a column is
    # present exactly when its quoted identifier is.
    create = generate_ddl_for_model(Article)[0]
    for name in ("kind", "routing_key", "tags", "layer_name"):
        check(
            f"ddl.{name} gets no column in the CREATE TABLE",
            f'"{name}"' not in create,
            create,
        )
    check(
        "ddl.the mixin's real column is still generated",
        '"origin"' in create,
        create,
    )

    extracted = _extracted_columns(Article)
    check(
        "migrate.the migration extractor sees no ClassVar column either",
        isinstance(extracted, frozenset)
        and extracted.isdisjoint({"kind", "routing_key", "layer_name"}),
        repr(extracted if isinstance(extracted, str) else sorted(extracted)),
    )


def test_a_classvar_is_still_readable() -> None:
    """A skipped annotation is not a removed attribute."""
    check("read.on the class", Article.kind == "article", repr(Article.kind))
    check(
        "read.a subscripted container value survives",
        Article.routing_key == ("articles", "content"),
        repr(Article.routing_key),
    )
    check(
        "read.inherited from the abstract mixin",
        Article.layer_name == "stamped",
        repr(Article.layer_name),
    )
    check(
        "read.an STI child overrides it like any class attribute",
        Note.kind == "note" and Article.kind == "article",
        f"{Note.kind!r}, {Article.kind!r}",
    )
    row = Article(title="t")
    check("read.on an instance", row.kind == "article", repr(row.kind))
    check(
        "read.and it is not per-instance state",
        "kind" not in row.__dict__ and "routing_key" not in row.__dict__,
        repr(sorted(row.__dict__)),
    )
    check(
        "dict.to_dict() carries no ClassVar key",
        set(row.to_dict()).isdisjoint({"kind", "routing_key", "tags", "layer_name"}),
        repr(sorted(row.to_dict())),
    )
    check(
        "dict.to_dict() still carries the real columns",
        {"title", "origin"} <= set(row.to_dict()),
        repr(sorted(row.to_dict())),
    )


def test_the_m2m_descriptor_is_reachable() -> None:
    """The case the annotation exists for: a CONSTRUCTED instance's relation.

    ``ManyToManyField`` is a non-data descriptor, so an instance attribute of
    the same name shadows it. Taking the name for a field assigned exactly that
    — the descriptor itself, as the field's default — and the documented
    ``await article.tags.add(...)`` had no ``add`` to call.
    """
    built = Article(title="constructed")
    check(
        "m2m.a constructed instance gives the manager, not the descriptor",
        isinstance(built.tags, M2MManager),
        type(built.tags).__name__,
    )
    # Short-circuits deliberately: when the attribute is the descriptor there is
    # no ``add`` to reach for, and this check is here to SAY that rather than to
    # stop the file on it.
    relation = built.tags
    check(
        "m2m.and the relation's first documented call resolves on it",
        isinstance(relation, M2MManager) and callable(relation.add),
        type(relation).__name__,
    )
    hydrated = Article.from_record({"id": 1, "title": "hydrated", "origin": "db"})
    check(
        "m2m.a hydrated instance gives the manager too",
        isinstance(hydrated.tags, M2MManager),
        type(hydrated.tags).__name__,
    )
    check(
        "m2m.the class attribute is still the descriptor",
        isinstance(Article.__dict__["tags"], ManyToManyField),
        repr(Article.__dict__["tags"]),
    )


def test_the_fast_path_is_not_the_price() -> None:
    """A ClassVar leaves the row-hydration plan exactly as it was."""
    check(
        "fast.a model declaring ClassVars keeps the fast path",
        Article.__dhi_from_record_fast__ is True,
        repr(Article.__dhi_from_record_fast__),
    )
    check(
        "fast.and no ClassVar is in the field list the row loop walks",
        set(Article.__dhi_field_names__).isdisjoint(
            {"kind", "routing_key", "tags", "layer_name"}
        ),
        repr(Article.__dhi_field_names__),
    )


async def _run_db() -> None:
    """The table PostgreSQL actually gets, and a row through it."""
    db = get_db()
    await create_table_for_model(Tag, db=db, drop=True)
    await create_table_for_model(Article, db=db, drop=True)

    live = await db.query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 ORDER BY column_name",
        _TABLE,
    )
    names = {r["column_name"] for r in live}
    check(
        "live.the created table has no ClassVar column",
        names.isdisjoint({"kind", "routing_key", "tags", "layer_name"}),
        repr(sorted(names)),
    )
    check(
        "live.the created table has the real ones",
        {"id", "title", "origin", "created_at", "updated_at"} <= names,
        repr(sorted(names)),
    )

    row = Article(title="saved")
    await row.save()
    back = await Article.objects.filter(id=row.id).first()
    check("live.the row round-trips", back is not None, "no row")
    if back is not None:
        check(
            "live.and reads its ClassVar off the class",
            back.kind == "article",
            back.kind,
        )

    await db.execute(f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    await db.execute(f"DROP TABLE IF EXISTS {_TAG_TABLE} CASCADE")


def test_the_admin_offers_no_form_field_for_a_classvar() -> None:
    """The admin introspects annotations on its own; it must read them the way
    the metaclass does, or it offers a form field for typed class state and
    then refuses every save for lacking a value nobody could give."""
    for model, names in (
        (Article, ("kind", "routing_key", "layer_name")),
        (Note, ("kind",)),
    ):
        offered = {f.name for f in _introspect_model(model)}
        for name in names:
            check(
                f"{model.__name__}: the admin offers no field named {name!r}",
                name not in offered,
                f"admin fields: {sorted(offered)}",
            )
        check(
            f"{model.__name__}: the admin still offers the real columns",
            {"title", "created_at"} <= offered,
            f"admin fields: {sorted(offered)}",
        )


def main() -> bool:
    print("\n── a ClassVar is not a column ──")
    test_a_classvar_is_not_a_column()
    print("\n── and is still the class attribute it declared ──")
    test_a_classvar_is_still_readable()
    test_the_m2m_descriptor_is_reachable()
    test_the_fast_path_is_not_the_price()
    test_the_admin_offers_no_form_field_for_a_classvar()
    print("\n── the table PostgreSQL gets ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
