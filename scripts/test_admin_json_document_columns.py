"""The admin edits every JSON document column, not just a mapping.

A model column annotated as a list, a tuple, a set or ``JSONValue`` is a JSON
document (a JSONB column), exactly as a ``dict`` column is. The admin knew
only the mapping: its widget mapping offered a JSON textarea for ``dict`` and
its form coercion parsed JSON for ``dict``, and every other container fell
through to a single-line input showing the value's Python repr and to
``str(raw)`` on save. The model's validator then refused the string ("Expected
list, got str"), so a model with a list JSON column — hyperticket's workflow
rules, whose ``actions`` is ``list[dict[str, JSONValue]]`` — could not be
saved from the admin at all, not even unchanged.

Now every container annotation (bare or parameterised, optional, or a union
that admits one, like ``JSONValue``) is a JSON document column: the form shows
its stored JSON text — the ORM's own writer (``serialize_for_json``), so a
tuple or set is its array, an enum member its value, a string a quoted JSON
string — and the save parses that text and reads it the way a row is read back
from the database (the ORM's stored-form reader), before the model's
validators hold it to the declaration. Text that is not JSON, or whose
top-level value is not the column's, is a form error naming the field.

The test drives the real edit page over HTTP: a row is stored through the
ORM, the edit page is loaded, every textarea is posted back exactly as shown,
and the row read back must equal the row that was stored, column by column,
in type as well as value. Then the add form, the refusals, and a nullable
column's NULL.

Run: uv run hyper-test admin_json_document_columns
"""

# hyper-test: db_isolated

import asyncio
import html
import json
import re
from enum import StrEnum
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import _introspect_model
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

DB_URL = isolated_database_url()

FORM = {"content-type": "application/x-www-form-urlencoded"}
JSON_COLUMNS = ("settings", "steps", "tints", "tags", "labels", "extra", "note")
_TEXTAREA = re.compile(r'<textarea name="([a-z_]+)"[^>]*>(.*?)</textarea>', re.DOTALL)


class Tint(StrEnum):
    RED = "red"
    BLUE = "blue"


class AjdDoc(TimestampMixin, Model):
    """One column of every JSON document shape an application declares."""

    class Meta:
        table = "admin_json_documents"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=80)
    settings: dict[str, int] = Field(default_factory=dict)
    steps: list[dict[str, JSONValue]] = Field(default_factory=list)
    tints: list[Tint] = Field(default_factory=list)
    tags: tuple[str, ...] = Field(default=())
    labels: set[str] = Field(default_factory=set)
    extra: JSONValue = Field(default=None, db_type="JSONB")
    note: list[str] | None = Field(default=None)


def _shown(page: str) -> dict[str, str]:
    """Every textarea on a rendered form, as the browser would post it."""
    return {name: html.unescape(text) for name, text in _TEXTAREA.findall(page)}


def _columns(row: AjdDoc) -> dict[str, JSONValue | tuple[str, ...] | set[str]]:
    """The JSON document columns of a row."""
    return {
        "settings": row.settings,
        "steps": row.steps,
        "tints": row.tints,
        "tags": row.tags,
        "labels": row.labels,
        "extra": row.extra,
        "note": row.note,
    }


def _same(stored: AjdDoc, fresh: AjdDoc) -> list[str]:
    """The JSON columns whose value or type differs between two rows."""
    before, after = _columns(stored), _columns(fresh)
    return [
        col
        for col in JSON_COLUMNS
        if before[col] != after[col] or type(before[col]) is not type(after[col])
    ]


def test_every_document_column_gets_the_json_widget() -> None:
    fields = {f.name: f for f in _introspect_model(AjdDoc)}
    for col in JSON_COLUMNS:
        check(
            f"{col} is offered as a JSON field",
            fields[col].widget == "json",
            f"widget={fields[col].widget!r}",
        )
    check("the plain string is still text", fields["name"].widget == "text")


async def test_an_unchanged_save_round_trips(client: TestClient) -> None:
    original = AjdDoc(
        name="round trip",
        settings={"seats": 5, "floor": -2},
        steps=[{"type": "assign", "team_id": 7, "urgent": True, "note": None}],
        tints=[Tint.BLUE, Tint.RED],
        tags=("b", "a"),
        labels={"x", "y"},
        extra="just a string",
        note=None,
    )
    await original.save()

    page = client.get(f"/admin/ajd/{original.id}/")
    check("the edit page renders", page.status == 200, f"status={page.status}")
    shown = _shown(page.text())
    # JSONB stores an object's keys in its own order, so the text is compared
    # as the document it spells.
    check(
        "the list column shows its JSON, not a Python repr",
        json.loads(shown.get("steps", "null"))
        == [{"type": "assign", "team_id": 7, "urgent": True, "note": None}]
        and "'" not in shown.get("steps", ""),
        f"steps={shown.get('steps')!r}",
    )
    check(
        "an enum list shows the members' values",
        shown.get("tints") == '["blue","red"]',
        f"tints={shown.get('tints')!r}",
    )
    check(
        "a tuple shows the array it is stored as",
        shown.get("tags") == '["b","a"]',
        f"tags={shown.get('tags')!r}",
    )
    check(
        "a stored string shows as a JSON string, so it is read back as one",
        shown.get("extra") == '"just a string"',
        f"extra={shown.get('extra')!r}",
    )
    check(
        "a NULL shows as the empty textarea",
        shown.get("note") == "",
        f"note={shown.get('note')!r}",
    )

    resp = client.post(
        f"/admin/ajd/{original.id}/",
        data=urlencode([("name", original.name), *shown.items()]),
        headers=FORM,
    )
    check("the unchanged save is accepted", resp.status == 302, f"{resp.status}")
    fresh = await AjdDoc.objects.get(id=original.id)
    differs = _same(original, fresh)
    check(
        "every JSON column reads back as it was stored, in value and type",
        differs == [],
        f"differs={differs} fresh={fresh.to_dict()!r}",
    )


async def test_the_add_form_stores_documents(client: TestClient) -> None:
    resp = client.post(
        "/admin/ajd/add/",
        data=urlencode(
            [
                ("name", "added"),
                ("settings", '{"seats": 3}'),
                ("steps", '[{"type": "add_tag", "tag_id": 4}]'),
                ("tints", '["red"]'),
                ("tags", '["one", "two"]'),
                ("labels", '["p"]'),
                ("extra", "[1, 2.5, null]"),
                ("note", '["n"]'),
            ]
        ),
        headers=FORM,
    )
    check("the add form is accepted", resp.status == 302, f"{resp.status}")
    row = await AjdDoc.objects.filter(name="added").first()
    check("the row exists", row is not None)
    if row is None:
        return
    check(
        "the list of mappings is stored as one",
        row.steps == [{"type": "add_tag", "tag_id": 4}],
        f"steps={row.steps!r}",
    )
    check(
        "the enum list holds members",
        row.tints == [Tint.RED] and type(row.tints[0]) is Tint,
        f"tints={row.tints!r}",
    )
    check("the tuple is a tuple", row.tags == ("one", "two"), f"{row.tags!r}")
    check("the set is a set", row.labels == {"p"}, f"{row.labels!r}")
    check("JSONValue holds the array", row.extra == [1, 2.5, None], f"{row.extra!r}")
    check("the optional list holds its list", row.note == ["n"], f"{row.note!r}")


async def test_refusals_name_the_field(client: TestClient) -> None:
    row = AjdDoc(name="refused", steps=[{"type": "keep"}])
    await row.save()
    cases = [
        ("steps", "[{not json", "Steps", "not valid JSON"),
        ("steps", '{"type": "x"}', "Steps", "must be a JSON array"),
        ("settings", "[1]", "Settings", "must be a JSON object"),
        ("tints", '["green"]', "Tints", "green"),
        ("tags", "null", "Tags", "got null"),
    ]
    for col, text, label, reason in cases:
        resp = client.post(
            f"/admin/ajd/{row.id}/",
            data=urlencode([("name", "refused"), (col, text)]),
            headers=FORM,
        )
        body = html.unescape(resp.text())
        check(
            f"{col}={text!r} is a form error naming the field",
            resp.status == 400 and label in body and reason in body,
            f"status={resp.status}",
        )
    fresh = await AjdDoc.objects.get(id=row.id)
    check(
        "and nothing was written",
        fresh.steps == [{"type": "keep"}],
        f"steps={fresh.steps!r}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(AjdDoc, db=db, drop=True)
        app = HyperApp(title="admin-json-documents", debug=False)
        admin = HyperAdmin(app, prefix="/admin", require_auth=False)
        admin.register(AjdDoc, slug="ajd")
        client = TestClient(app)

        print("\n── what the form offers ──")
        test_every_document_column_gets_the_json_widget()
        print("\n── load, save unchanged, read back ──")
        await test_an_unchanged_save_round_trips(client)
        print("\n── the add form ──")
        await test_the_add_form_stores_documents(client)
        print("\n── what it refuses ──")
        await test_refusals_name_the_field(client)

        await db.execute("DROP TABLE IF EXISTS admin_json_documents")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
