"""A validator attached with ``Annotated`` leaves the column its type.

What was wrong: every reader of a model's column types — the DDL type mapper
(``_field_to_sql_type`` via ``_annotation_pg_key``), NOT NULL inference
(``_annotation_is_nullable``), the migration extractor, the REST/form/admin
type readers — took the annotation as written. For ``settings:
Annotated[dict[str, JSONValue], org_settings]`` the origin is the generic alias
``dict[str, JSONValue]`` (not a class), so the key fell through to the text of
the annotation, ``Annotated``, matched no mapping, and the column was created
TEXT instead of JSONB; ``Annotated[str | None, f]`` read as NOT NULL. The
validation engine already applied a callable in ``Annotated`` metadata, so the
only way to keep the column right was to keep the validator off the field — the
organizations model carries a side table of per-field validators for exactly
that reason.

The fix: ``declared_annotations`` — the one reader every type decision goes
through — strips ``Annotated`` wherever it sits (the whole annotation, a union
member, nested, and the text of a PEP 563 string annotation), so the column's
type, nullability and DDL are the wrapped type's; the metadata stays the
validation engine's, which reads the full hints itself.

What this proves: the DDL of a model whose fields carry validators in
``Annotated`` has JSONB, nullable and NOT NULL columns exactly as the plain
annotations would; the migration extractor agrees and a live table created
from the model diffs empty; the validators run on construction (refusing and
normalizing), on ``save()`` of an assigned value, and on ``update()``; a JSON
value round-trips as a dict; and the text of a string (``from __future__``)
annotation is unwrapped by the same rule, nested and inside a union.

Peak RSS from the run JSON: 73 MB.

Run: uv run hyper-test annotated_fields
"""

# hyper-test: db_isolated

import asyncio
from typing import Annotated

from hyperdjango.database import Database, set_db
from hyperdjango.migrations import DatabaseIntrospector, ModelExtractor, SchemaDiffer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    _annotation_is_nullable,
    _annotation_pg_key,
    create_table_for_model,
    declared_annotations,
    generate_ddl_for_model,
    strip_annotated,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


def settings_ok(value: dict[str, str]) -> dict[str, str]:
    if "forbidden" in value:
        raise ValueError("settings may not carry 'forbidden'")
    return {key.lower(): item for key, item in value.items()}


def nick_ok(value: str | None) -> str | None:
    if value is not None and not value.isalnum():
        raise ValueError("nick must be alphanumeric")
    return value


def positive(value: int) -> int:
    if value <= 0:
        raise ValueError("count must be positive")
    return value


class AnRow(TimestampMixin, Model):
    class Meta:
        table = "an_rows"

    id: int = Field(primary_key=True, auto=True)
    settings: Annotated[dict[str, str], settings_ok] = Field(default_factory=dict)
    nick: Annotated[str | None, nick_ok] = Field(default=None)
    tag: Annotated[str, nick_ok] | None = Field(default=None)
    count: Annotated[int, positive] = Field(default=1)


def column_line(create: str, column: str) -> str:
    for line in create.splitlines():
        if line.strip().startswith(f'"{column}" '):
            return line.strip()
    return ""


def test_ddl() -> None:
    create = generate_ddl_for_model(AnRow)[0]
    lines = {c: column_line(create, c) for c in ("settings", "nick", "tag", "count")}
    check(
        "Annotated[dict[...], fn] is a JSONB column, NOT NULL",
        lines["settings"].startswith('"settings" JSONB NOT NULL'),
        lines["settings"],
    )
    check(
        "Annotated[str | None, fn] and Annotated[str, fn] | None are nullable TEXT",
        lines["nick"].startswith('"nick" TEXT')
        and "NOT NULL" not in lines["nick"]
        and lines["tag"].startswith('"tag" TEXT')
        and "NOT NULL" not in lines["tag"],
        f"{lines['nick']} / {lines['tag']}",
    )
    check(
        "Annotated[int, fn] is INTEGER NOT NULL",
        lines["count"].startswith('"count" INTEGER NOT NULL'),
        lines["count"],
    )
    texts = {
        "Annotated[dict[str, int], f] | None": "dict[str, int] | None",
        "typing.Annotated[Annotated[int, g], f]": "int",
        "Optional[Annotated[str, f(1, 2)]]": "Optional[str]",
        "list[int]": "list[int]",
    }
    got = {text: strip_annotated(text) for text in texts}
    check(
        "a PEP 563 string annotation is unwrapped by the same rule",
        got == texts
        and _annotation_pg_key(strip_annotated("Annotated[dict[str, int], f]"))
        == "dict"
        and _annotation_is_nullable(strip_annotated("Annotated[str | None, f]")),
        f"got={got}",
    )
    types = {
        name: col.type_sql
        for name, col in ModelExtractor.extract(AnRow).columns.items()
    }
    check(
        "the migration extractor reads the same types",
        types["settings"] == "JSONB" and types["count"] == "INTEGER",
        f"types={types}",
    )
    check(
        "declared_annotations hands every type reader the unwrapped type",
        declared_annotations(AnRow)["settings"] == dict[str, str],
        repr(declared_annotations(AnRow)["settings"]),
    )


async def test_validation(db: Database) -> None:
    refused: list[str] = []
    for kwargs in (
        {"settings": {"forbidden": "x"}},
        {"nick": "no spaces!"},
        {"count": 0},
    ):
        try:
            AnRow(**kwargs)
        except ValueError as exc:
            refused.append(str(exc))
    check(
        "each Annotated validator refuses on construction",
        len(refused) == 3,
        f"refused={refused}",
    )
    row = AnRow(settings={"Theme": "dark"}, nick="alice", count=2)
    check(
        "a validator's normalized value is what the instance holds",
        row.settings == {"theme": "dark"},
        repr(row.settings),
    )
    await row.save()
    stored = await db.query_val("SELECT settings FROM an_rows WHERE id = $1", row.id)
    loaded = await AnRow.objects.get(id=row.id)
    check(
        "the JSONB column stores and returns a dict",
        stored == {"theme": "dark"} and loaded.settings == {"theme": "dark"},
        f"stored={stored!r} loaded={loaded.settings!r}",
    )

    loaded.count = -3
    save_refused = False
    try:
        await loaded.save()
    except ValueError:
        save_refused = True
    update_refused = False
    try:
        await AnRow.objects.filter(id=row.id).update(settings={"forbidden": "y"})
    except ValueError:
        update_refused = True
    after = await db.query_one(
        "SELECT count, settings FROM an_rows WHERE id = $1", row.id
    )
    check(
        "save() of an assigned value and update() go through the same validators",
        save_refused and update_refused and after["count"] == 2,
        f"save_refused={save_refused} update_refused={update_refused} after={after}",
    )

    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"an_rows"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(AnRow)], snapshot)
    check(
        "a table created from the model diffs empty against it",
        not ops,
        "; ".join(op.description() for op in ops),
    )


async def run() -> bool:
    test_ddl()
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(AnRow, db=db, drop=True)
        await test_validation(db)
    finally:
        await db.execute("DROP TABLE IF EXISTS an_rows CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
