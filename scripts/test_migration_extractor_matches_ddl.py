#!/usr/bin/env python3
"""The migration extractor and the CREATE TABLE generator describe one column.

``generate_ddl_for_model`` is what ``hyper setup`` runs, so it decides what a
model's table actually IS. ``ModelExtractor`` decides what ``makemigrations``
believes that table should be, and the difference between the two becomes an
``ALTER`` in a generated migration. Every question the two answer differently is
therefore drift that never converges: the ALTER is emitted, applied, and emitted
again on the next run, because the table it changes was never going to match a
belief derived a second way.

The extractor used to derive each column a second way, from the class body, and
five things came out different:

- A plainly-defaulted column (``label: str = "unset"``) raised
  ``AttributeError``. The declaration is a string, not a ``FieldInfo``, and it
  was asked for ``vector_dimensions``; the two ``getattr`` guards above that
  line stopped half way. Any model with one could not be extracted at all.
- A PEP 563 string annotation (every annotation in a module with
  ``from __future__ import annotations``) fell through to TEXT, so a
  ``datetime`` column was believed to be text.
- A column whose type comes from a registered custom field — ``create_field(
  EmailField())`` is ``varchar(254)``, a ``SlugField`` ``varchar(50)``, a
  ``MoneyField`` a sized ``NUMERIC`` — was believed to be TEXT.
- ``Field(max_length=100)``, a VALIDATION constraint, was turned into a
  ``VARCHAR(100)`` column the CREATE TABLE never emits.
- An enum default was rendered with ``str()`` of the member, so a column created
  with ``DEFAULT 'draft'`` was believed to want ``DEFAULT 'ContentState.DRAFT'``
  — a value the enum cannot parse, which the generated ALTER would have written
  into every row inserted without one.

And a sixth, structural: an STI child's columns live on the parent's shared
table and the CREATE TABLE creates them there, but the extractor did not carry
them, so a diff read each as a column the models no longer declare — a DROP
COLUMN for data a child model is actively using.

Each column below is asked of BOTH authorities and the rendered clauses must be
the same clause. Reverting the delegation in ``ModelExtractor`` fails this file:
the plain-default model raises during extraction, and the custom-field, string
annotation, max_length, enum-default and STI columns each report the two
clauses they produce.
"""

# hyper-test: unit

import enum
import re
from datetime import datetime
from decimal import Decimal

from hyperdjango.fields import EmailField, MoneyField, SlugField, create_field
from hyperdjango.migrations import CreateTable, ModelExtractor
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import DatabaseDefault, Field, Model, generate_ddl_for_model
from hyperdjango.testkit import check, finish, run_main

_TABLE_LEVEL = ("PRIMARY KEY", "UNIQUE (", "UNIQUE(", "FOREIGN KEY")

# The two generators quote identifiers differently (one always, one never) and
# indent differently; neither difference reaches PostgreSQL. Everything that
# does — the type, PRIMARY KEY, NOT NULL, UNIQUE, the DEFAULT expression and the
# REFERENCES action — is compared verbatim and in order, because both generators
# emit those parts in the same order.


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace('"', "")).strip()


def _clauses(create_sql: str) -> dict[str, str]:
    """Split a CREATE TABLE body into one normalized clause per column."""
    body = create_sql[create_sql.index("(\n") + 2 : create_sql.rindex("\n)")]
    out: dict[str, str] = {}
    for raw in body.split(",\n"):
        line = _normalize(raw)
        if not line or line.startswith(_TABLE_LEVEL):
            continue
        name, rest = line.split(" ", 1)
        out[name] = rest
    return out


def _ddl_clauses(model_cls) -> dict[str, str]:
    return _clauses(generate_ddl_for_model(model_cls)[0])


def _extractor_clauses(model_cls) -> dict[str, str]:
    schema = ModelExtractor.extract(model_cls)
    op = CreateTable(table=schema.table, columns=list(schema.columns.values()))
    return _clauses(op.up_sql().rstrip(";"))


def _clauses_or_empty(model_cls) -> dict[str, str]:
    """The extractor's clauses, or none of them if it could not read the model.

    Same reason as :func:`_agree`: a model the extractor raises on must fail
    its own checks with what it raised, not stop the file before the other
    defects are reached.
    """
    try:
        return _extractor_clauses(model_cls)
    except AttributeError as exc:
        return {"__error__": f"extraction raised AttributeError: {exc}"}


def _clause(clauses: dict[str, str], column: str) -> str:
    return clauses.get(column) or clauses.get("__error__", "<no such column>")


def _agree(label: str, model_cls, *, columns: tuple[str, ...]) -> None:
    """Both authorities must render the named columns identically.

    A model the extractor cannot read at all fails every one of its columns
    rather than aborting the file: extraction raising is one of the defects
    this file detects, and a raise that stopped the run would hide the five
    others behind it.
    """
    ddl = _ddl_clauses(model_cls)
    try:
        ext = _extractor_clauses(model_cls)
    except AttributeError as exc:
        for column in columns:
            check(
                f"{label}: {column} clause agrees",
                False,
                f"extraction raised AttributeError: {exc}",
            )
        return
    for column in columns:
        check(
            f"{label}: {column} clause agrees",
            column in ddl and column in ext and ddl[column] == ext[column],
            f"create table={ddl.get(column)!r} extractor={ext.get(column)!r}",
        )


# ── Models ───────────────────────────────────────────────────────────────────


class Status(enum.Enum):
    DRAFT = "draft"
    LIVE = "live"


class Shape(enum.Enum):
    ROUND = "round"
    FLAT = "flat"


class XmDefaults(TimestampMixin, Model):
    """Every shape of default and declaration a column can carry."""

    class Meta:
        table = "xm_defaults"

    id: int = Field(primary_key=True, auto=True)
    # A BARE default: the class attribute is the value, not a FieldInfo. This
    # is the declaration that used to make extraction raise outright.
    label: str = "unset"
    count: int = 0
    enabled: bool = True
    # A bare enum default.
    shape: Shape = Shape.ROUND
    # Field()-declared defaults, including an enum member.
    title: str = Field(default="untitled")
    status: Status = Field(default=Status.DRAFT)
    # A database-side default.
    created_key: str = Field(db_default=DatabaseDefault("gen_random_uuid()::text"))
    # Explicitly nullable despite a non-optional annotation.
    note: str = Field(default=None)
    optional_note: str | None = Field(default=None)
    # A column with no default at all.
    required: str = Field()


class XmEnums(TimestampMixin, Model):
    """Enum defaults, on a model with no bare declaration.

    Separated from :class:`XmDefaults` on purpose: a model that also carries a
    plainly-defaulted column could not be extracted AT ALL by the derivation
    this replaced, and that extraction failure would stand in for — and hide —
    the separate defect in how an enum default is spelled.
    """

    class Meta:
        table = "xm_enums"

    id: int = Field(primary_key=True, auto=True)
    status: Status = Field(default=Status.DRAFT)
    shape: Shape = Field(default=Shape.FLAT)


class XmTypes(TimestampMixin, Model):
    """Every shape of column TYPE resolution."""

    class Meta:
        table = "xm_types"

    id: int = Field(primary_key=True, auto=True)
    # A registered custom field decides its own column type.
    email: str = create_field(EmailField())
    slug: str = create_field(SlugField())
    amount: Decimal = create_field(
        MoneyField(max_digits=18, decimal_places=6), default=None
    )
    # max_length is a validation constraint; the column is TEXT.
    nickname: str = Field(max_length=100)
    # db_type is how a narrowed column is asked for.
    code: str = Field(db_type="VARCHAR(8)")
    wide: int = Field(db_type="BIGINT")
    # A PEP 563 string annotation, as `from __future__ import annotations`
    # produces for every column in a module that enables it. Written quoted on
    # purpose — the point of the column is that the annotation reaching the DDL
    # generators is a STRING — so the unquoting fix is suppressed here.
    period_start: "datetime | None" = Field(default=None)  # noqa: UP037
    quantity: "Decimal" = Field(max_digits=12, decimal_places=4, default=None)  # noqa: UP037
    payload: dict[str, int] = Field(default=None)


class XmBigKey(TimestampMixin, Model):
    """A 64-bit identity key — BIGSERIAL in DDL, BIGINT + is_auto here."""

    class Meta:
        table = "xm_big_key"

    id: int = Field(primary_key=True, auto=True, big=True)
    name: str = Field(default="")


class XmTextKey(TimestampMixin, Model):
    class Meta:
        table = "xm_text_key"

    id: str = Field(primary_key=True)
    name: str = Field(default="")


class XmRefs(TimestampMixin, Model):
    """Foreign keys take the target key's type, not their own annotation."""

    class Meta:
        table = "xm_refs"

    id: int = Field(primary_key=True, auto=True)
    owner_id: str = Field(foreign_key=XmTextKey, on_delete="CASCADE")
    big_id: int | None = Field(foreign_key=XmBigKey, default=None)


class XmContent(TimestampMixin, Model):
    """STI parent — children add their own columns to THIS table."""

    class Meta:
        table = "xm_content"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="xmcontent")
    title: str = Field(default="")


class XmArticle(XmContent):
    class Meta:
        sti = True
        sti_type = "article"

    word_count: int = Field(default=0)


class XmVideo(XmContent):
    class Meta:
        sti = True
        sti_type = "video"

    duration_secs: int = Field(default=0)
    video_url: str = Field(default="")


# ── Tests ────────────────────────────────────────────────────────────────────


def test_defaults() -> None:
    print("\n=== Defaults and declarations ===")
    _agree(
        "defaults",
        XmDefaults,
        columns=(
            "id",
            "label",
            "count",
            "enabled",
            "shape",
            "title",
            "status",
            "created_key",
            "note",
            "optional_note",
            "required",
            "created_at",
            "updated_at",
        ),
    )
    ext = _clauses_or_empty(XmDefaults)
    label, key = _clause(ext, "label"), _clause(ext, "created_key")
    note, required = _clause(ext, "note"), _clause(ext, "required")
    check(
        "bare literal default reaches the column",
        "DEFAULT 'unset'" in label,
        f"got {label!r}",
    )
    check(
        "database-side default is emitted verbatim",
        "DEFAULT gen_random_uuid()::text" in key,
        f"got {key!r}",
    )
    check(
        "default=None makes the column nullable",
        "NOT NULL" not in note,
        f"got {note!r}",
    )
    check(
        "a column with no default is NOT NULL",
        "NOT NULL" in required and "DEFAULT" not in required,
        f"got {required!r}",
    )


def test_enum_defaults() -> None:
    print("\n=== Enum defaults ===")
    _agree("enums", XmEnums, columns=("id", "status", "shape"))
    ext = _clauses_or_empty(XmEnums)
    status, shape = _clause(ext, "status"), _clause(ext, "shape")
    # The DEFAULT is the value the column STORES, not the member's repr: a
    # column created with DEFAULT 'draft' that is told to SET DEFAULT
    # 'Status.DRAFT' takes a value the enum cannot parse back.
    check(
        "enum default is the stored value",
        "DEFAULT 'draft'" in status and "Status." not in status,
        f"got {status!r}",
    )
    check(
        "second enum default is the stored value",
        "DEFAULT 'flat'" in shape and "Shape." not in shape,
        f"got {shape!r}",
    )
    bare = _clause(_clauses_or_empty(XmDefaults), "shape")
    check(
        "a BARE enum default is the stored value too",
        "DEFAULT 'round'" in bare and "Shape." not in bare,
        f"got {bare!r}",
    )


def test_types() -> None:
    print("\n=== Column types ===")
    _agree(
        "types",
        XmTypes,
        columns=(
            "id",
            "email",
            "slug",
            "amount",
            "nickname",
            "code",
            "wide",
            "period_start",
            "quantity",
            "payload",
        ),
    )
    ext = _clauses_or_empty(XmTypes)
    for column, expected, why in (
        ("email", "varchar(254)", "custom field decides its column type"),
        ("slug", "varchar(50)", "slug custom field decides its column type"),
        ("amount", "numeric(18, 6)", "money custom field decides its column type"),
        ("nickname", "TEXT", "max_length alone leaves the column TEXT"),
        ("period_start", "TIMESTAMPTZ", "a string annotation resolves to its type"),
        (
            "quantity",
            "NUMERIC(12, 4)",
            "a string Decimal annotation keeps its precision",
        ),
        ("payload", "JSONB", "a dict column is JSONB"),
    ):
        got = _clause(ext, column)
        check(why, got.startswith(expected), f"got {got!r}")


def test_keys_and_refs() -> None:
    print("\n=== Identity keys and foreign keys ===")
    _agree("big key", XmBigKey, columns=("id", "name"))
    _agree("text key", XmTextKey, columns=("id", "name"))
    _agree("refs", XmRefs, columns=("id", "owner_id", "big_id"))
    big = _clause(_clauses_or_empty(XmBigKey), "id")
    check(
        "a big identity key renders BIGSERIAL",
        big.startswith("BIGSERIAL"),
        f"got {big!r}",
    )
    refs = _clauses_or_empty(XmRefs)
    owner, big_id = _clause(refs, "owner_id"), _clause(refs, "big_id")
    check(
        "a FK to a text key is a text column",
        owner.startswith("TEXT"),
        f"got {owner!r}",
    )
    check(
        "a FK to a big key is a bigint column",
        big_id.startswith("BIGINT"),
        f"got {big_id!r}",
    )


def test_sti_children() -> None:
    print("\n=== STI child columns ===")
    ddl = _ddl_clauses(XmContent)
    ext = _clauses_or_empty(XmContent)
    for column in ("word_count", "duration_secs", "video_url"):
        check(
            f"STI child column {column} is part of the parent's table",
            column in ext,
            f"extractor columns: {sorted(ext)}",
        )
    _agree(
        "sti",
        XmContent,
        columns=("id", "type", "title", "word_count", "duration_secs", "video_url"),
    )
    check(
        "STI child columns are nullable",
        all(
            "NOT NULL" not in ddl[c]
            for c in ("word_count", "duration_secs", "video_url")
        ),
        f"got {[ddl[c] for c in ('word_count', 'duration_secs', 'video_url')]}",
    )


def test_extract_all_picks_the_table_owner() -> None:
    print("\n=== extract_all is one schema per table ===")
    try:
        schemas = ModelExtractor.extract_all()
    except AttributeError as exc:
        # extract_all walks every registered model, so a single model it cannot
        # read takes the whole registry with it. That is a result, not a reason
        # to stop.
        check("extract_all reads every registered model", False, str(exc))
        return
    tables = [schema.table for schema in schemas]
    check(
        "no table appears twice",
        len(tables) == len(set(tables)),
        f"duplicates: {sorted({t for t in tables if tables.count(t) > 1})}",
    )
    content = [schema for schema in schemas if schema.table == "xm_content"]
    check("the STI table has exactly one schema", len(content) == 1)
    if content:
        check(
            "and it is the parent's — every child's columns are on it",
            {"word_count", "duration_secs", "video_url"} <= set(content[0].columns),
            f"got {sorted(content[0].columns)}",
        )


def main() -> int:
    test_defaults()
    test_enum_defaults()
    test_types()
    test_keys_and_refs()
    test_sti_children()
    test_extract_all_picks_the_table_owner()
    return finish()


if __name__ == "__main__":
    run_main(main)
