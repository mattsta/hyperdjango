"""Every write surface holds a value to its field's declaration, or refuses it by name.

What was wrong: the validation engine ran only in a model's constructor. A
value assigned afterwards and saved (``item.qty = -5; await item.save()``),
handed to ``QuerySet.update()``, carried by ``bulk_update``, applied as
``update_or_create`` defaults, loaded from a fixture, or posted through the
admin's add/change/list-editable/inline writers reached PostgreSQL unchecked
against ``Field(ge=0)``, ``max_length`` or ``pattern``. A string holding NUL
passed the engine and died in PostgreSQL as a 500. A ``ValidationErrors``
escaping to the response boundary was a 400 with no ``errors`` map, so the
caller could not tell which field to change. The table itself held none of
the bounds, so a raw statement bypassed all of them. A ModelSerializer derived
a second, weaker constraint dict from the model (``gt`` read as an inclusive
``min_value``, ``pattern`` never, a mixin's column never), and every request
serializer silently dropped a key it did not declare.

The fix routes every writer through ONE function,
``hyperdjango.validation.core.model.validate_write``, built on the model's own
compiled per-field validators (the native ``validate_field`` call or the
Python closure — the check the constructor runs); registers
``ValidationErrors`` as a 400 whose body carries ``errors``; has a ``str``
field refuse C0 controls other than TAB/LF/CR and lone surrogates (opt-out
``Field(allow_control_chars=True)``, NUL refused regardless) in both the
native and the Python validator; derives a CHECK constraint from every numeric
bound and text length; has ModelSerializer/ModelForm fields call the model
field's validator; and has request serializers refuse unknown keys by name
(opt-out ``allow_unknown_fields = True``).

What this proves, each against a real table in this file's own schema:
set-then-save, a first save of a mutated instance, ``update()``,
``bulk_create``, ``bulk_update``, ``update_or_create``/``get_or_create``
defaults, ``loaddata``, and the admin add form, change form and list-editable
writer each refuse an out-of-bounds, over-long, off-pattern or
NUL value naming the field — and the row afterwards holds exactly what it held
before. An ``F()`` update is left to the database, whose derived CHECK refuses
it. The CHECK refuses a raw INSERT/UPDATE. The boundary answers 400 with the
``errors`` map. Serializers refuse unknown keys by name, keep read-only keys
known, honour the opt-out, and enforce the model's exclusive bound, pattern
and a mixin-declared bound. A ModelForm refuses what save() refuses. A
normalizing validator's output is what the row and the instance both hold.
A load of explicit primary keys moves the table's sequence past them, so the
next save does not collide with a loaded row.

Peak RSS from the run JSON: 168 MB (the interpreter, the native module and
one HyperAdmin instance; the file writes a few dozen rows).

The table is created once for the file and emptied before each case with the
suite's row-level reset (``reset_tables``), never dropped and recreated.

Run: uv run hyper-test write_boundary_validation
"""

# hyper-test: db_isolated

import asyncio
import json
from urllib.parse import urlencode

from hyperdjango import _hyperdjango_native as native
from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.exceptions import exception_to_response
from hyperdjango.expressions import F
from hyperdjango.fixtures import loaddata
from hyperdjango.forms import ModelForm
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    model_check_constraints,
)
from hyperdjango.request import Request
from hyperdjango.rest import ModelSerializer
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_tables
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.validator import ValidationErrors

DB_URL = isolated_database_url()


class WbvScored(Model):
    """An abstract parent: its column's bound must reach every write surface."""

    class Meta:
        abstract = True

    score: int = Field(default=0, ge=0, le=10)


class WbvItem(WbvScored, TimestampMixin, Model):
    class Meta:
        table = "wbv_items"

    id: int = Field(primary_key=True, auto=True)
    # Unique: get_or_create/update_or_create look rows up by it.
    name: str = Field(max_length=20, unique=True)
    qty: int = Field(default=0, ge=0)
    rank: int = Field(default=1, gt=0)
    slug: str = Field(default="ok", pattern=r"[a-z]+\Z")
    label: str = Field(default="", strip_whitespace=True)
    raw: str = Field(default="", allow_control_chars=True)


class WbvItemSerializer(ModelSerializer):
    class Meta:
        model = WbvItem
        fields = ["id", "name", "qty", "rank", "slug", "score"]
        read_only_fields = ["id"]


class WbvPlanSerializer(Serializer):
    plan: str = SerializerField(max_length=20)


class WbvPassThroughSerializer(Serializer):
    allow_unknown_fields = True
    plan: str = SerializerField(max_length=20)


class WbvItemForm(ModelForm):
    class Meta:
        model = WbvItem
        fields = ["name", "qty", "slug"]


class WbvText(BaseModel):
    """A plain engine model: `note` compiles native, `code` (pattern) Python."""

    note: str = ""
    code: str = Field(default="a", pattern=r"[a-z\x00-\x1f]*\Z")
    raw: str = Field(default="", allow_control_chars=True)


def refused_fields(exc: ValidationErrors) -> set[str]:
    return {failure.field for failure in exc.errors}


async def row_of(db: Database, pk: int) -> dict[str, object] | None:
    return await db.query_one(
        "SELECT name, qty, rank, slug, label, score FROM wbv_items WHERE id = $1", pk
    )


async def seeded(db: Database) -> WbvItem:
    """One item, in a table emptied with its identity started over."""
    await reset_tables(db, [WbvItem])
    item = WbvItem(name="widget", qty=3)
    await item.save()
    return item


def test_engine_text_refusal() -> None:
    print("\n=== a str field refuses C0 controls and lone surrogates ===")
    cases = [
        ("NUL, native path", {"note": "a\x00b"}, "note"),
        ("ESC, native path", {"note": "\x1b[31mred"}, "note"),
        ("NUL, Python path (pattern admits it)", {"code": "a\x00"}, "code"),
        ("BEL, Python path (pattern admits it)", {"code": "a\x07"}, "code"),
        ("lone surrogate", {"note": "x\ud800"}, "note"),
        ("NUL under the opt-out", {"raw": "a\x00"}, "raw"),
    ]
    for label, kwargs, field in cases:
        try:
            WbvText(**kwargs)
            got: set[str] = set()
        except ValidationErrors as exc:
            got = refused_fields(exc)
        check(f"{label} is refused naming {field!r}", got == {field}, f"{got}")
    accepted = WbvText(note="tab\there\nline\r\n", raw="bell\x07")
    check(
        "TAB/LF/CR are text, and the opt-out admits BEL",
        accepted.note == "tab\there\nline\r\n" and accepted.raw == "bell\x07",
    )
    # The native validator answers the same question from the constraint row.
    str_row = (3, 0, None, None, None, None, None, None, None, 1, 0, 0, 0, 0, 0, 0)
    try:
        native.validate_field("x\x01", "note", str_row)
        message = ""
    except ValueError as exc:
        message = str(exc)
    check(
        "native validate_field names the control character",
        "U+0001" in message,
        message,
    )
    opt_out_row = str_row[:15] + (1,)
    check(
        "native validate_field honours the opt-out slot",
        native.validate_field("x\x01", "raw", opt_out_row) == "x\x01",
    )


async def test_set_then_save(db: Database) -> None:
    print("\n=== assignment after construction is validated at save ===")
    item = await seeded(db)
    before = await row_of(db, item.id)
    for field, value in (
        ("qty", -5),
        ("name", "x" * 10_000),
        ("slug", "UPPER!"),
        ("name", "nul\x00byte"),
        ("rank", 0),
        ("score", 11),
    ):
        fresh = await WbvItem.objects.get(id=item.id)
        # dynamic-attr: the field under test is named by the case table
        setattr(fresh, field, value)
        try:
            await fresh.save()
            got: set[str] = set()
        except ValidationErrors as exc:
            got = refused_fields(exc)
        check(f"save() refuses {field}={value!r:.20}", got == {field}, f"{got}")
    check("and the row is unchanged", await row_of(db, item.id) == before)

    unsaved = WbvItem(name="new")
    unsaved.qty = -1
    try:
        await unsaved.save()
        refused = False
    except ValidationErrors as exc:
        refused = refused_fields(exc) == {"qty"}
    count = await db.query_val("SELECT count(*) FROM wbv_items")
    check("a first save of a mutated instance is refused too", refused)
    check("and inserts nothing", count == 1, f"count={count}")

    normal = await WbvItem.objects.get(id=item.id)
    normal.label = "  padded  "
    await normal.save()
    stored = await db.query_val("SELECT label FROM wbv_items WHERE id = $1", item.id)
    check(
        "a normalizing validator's output is what the row and the instance hold",
        stored == "padded" and normal.label == "padded",
        f"row={stored!r} instance={normal.label!r}",
    )


async def test_queryset_writers(db: Database) -> None:
    print("\n=== update / bulk_create / bulk_update / *_or_create ===")
    item = await seeded(db)
    before = await row_of(db, item.id)

    try:
        await WbvItem.objects.filter(id=item.id).update(qty=-7, name="ok")
        got: set[str] = set()
    except ValidationErrors as exc:
        got = refused_fields(exc)
    check("update() refuses a literal qty=-7", got == {"qty"}, f"{got}")
    check("and the row is unchanged", await row_of(db, item.id) == before)

    try:
        await WbvItem.objects.filter(id=item.id).update(qty=F("qty") - 100)
        message = ""
    except DatabaseError as exc:
        message = str(exc)
    check(
        "an F() update is the database's to refuse, by the derived CHECK",
        "wbv_items_qty_field_" in message,
        message,
    )

    await WbvItem.objects.bulk_create(
        [WbvItem(name="a"), WbvItem(name="b"), WbvItem(name="c")]
    )
    # A bulk_create whose later row is bad inserts none of the batch.
    bad = WbvItem(name="e")
    bad.slug = "Nope"
    try:
        await WbvItem.objects.bulk_create([WbvItem(name="d"), bad])
        got = set()
    except ValidationErrors as exc:
        got = refused_fields(exc)
    names = sorted(r.name for r in await WbvItem.objects.all())
    check("bulk_create refuses the batch naming slug", got == {"slug"}, f"{got}")
    check("and inserts none of it", names == ["a", "b", "c", "widget"], f"{names}")

    loaded = await WbvItem.objects.filter(name__in=["a", "b"]).order_by("name").all()
    loaded[0].qty = 5
    loaded[1].qty = -2
    try:
        await WbvItem.objects.bulk_update(loaded, ["qty"])
        got = set()
    except ValidationErrors as exc:
        got = refused_fields(exc)
    qtys = await db.query(
        "SELECT name, qty FROM wbv_items WHERE name IN ('a', 'b') ORDER BY name"
    )
    check("bulk_update refuses qty=-2", got == {"qty"}, f"{got}")
    check(
        "and writes neither row",
        [(r["name"], r["qty"]) for r in qtys] == [("a", 0), ("b", 0)],
        f"{qtys}",
    )

    try:
        await WbvItem.objects.update_or_create(name="widget", defaults={"qty": -3})
        got = set()
    except ValidationErrors as exc:
        got = refused_fields(exc)
    check("update_or_create refuses its defaults", got == {"qty"}, f"{got}")
    check("and the row is unchanged", await row_of(db, item.id) == before)

    try:
        await WbvItem.objects.get_or_create(name="fresh", defaults={"rank": 0})
        got = set()
    except ValidationErrors as exc:
        got = refused_fields(exc)
    missing = await WbvItem.objects.filter(name="fresh").count()
    check("get_or_create refuses its defaults", got == {"rank"}, f"{got}")
    check("and creates nothing", missing == 0, f"count={missing}")


async def test_loaddata(db: Database) -> None:
    print("\n=== loaddata ===")
    await seeded(db)
    fixture = json.dumps(
        [
            {"model": "wbv_items", "pk": 50, "fields": {"name": "ok-row", "qty": 1}},
            {"model": "wbv_items", "pk": 51, "fields": {"name": "bad-row", "qty": -9}},
        ]
    )
    result = await loaddata(fixture, db=db)
    rows = await db.query_val("SELECT count(*) FROM wbv_items WHERE id IN (50, 51)")
    check(
        "loaddata reports the refused record naming qty",
        any("qty" in error for error in result.errors),
        f"{result.errors}",
    )
    check("and the load leaves no row behind", rows == 0, f"rows={rows}")

    # Explicit keys do not advance the column's sequence; the load moves it past
    # them, so the next save draws a key no loaded row holds.
    loaded = await loaddata(
        json.dumps(
            [
                {"model": "wbv_items", "pk": 2, "fields": {"name": "two"}},
                {"model": "wbv_items", "pk": 60, "fields": {"name": "sixty"}},
            ]
        ),
        db=db,
    )
    after = WbvItem(name="after-load")
    try:
        await after.save()
        saved = after.id
    except DatabaseError as exc:
        saved = str(exc)
    check(
        "a save after loading explicit keys draws a key past them",
        loaded.errors == [] and isinstance(saved, int) and saved > 60,
        f"errors={loaded.errors} id={saved!r}",
    )


def _post(path: str, fields: list[tuple[str, str]]) -> Request:
    body = urlencode(fields).encode()
    return Request(
        method="POST",
        path=path,
        headers={
            "content-type": "application/x-www-form-urlencoded",
            "content-length": str(len(body)),
        },
        body=body,
    )


async def test_admin_writers(db: Database) -> None:
    print("\n=== the admin's writers ===")
    item = await seeded(db)
    before = await row_of(db, item.id)
    app = HyperApp("wbv-admin-probe")
    admin = HyperAdmin(app, require_auth=False)
    config = admin.register(
        WbvItem, slug="wbv-items", list_display=["name", "qty"], list_editable=["qty"]
    )

    edit = admin._make_edit_handler(config)
    request = _post(
        f"/admin/wbv-items/{item.id}/",
        [
            ("name", "widget"),
            ("qty", "-3"),
            ("rank", "1"),
            ("slug", "ok"),
            ("label", ""),
            ("raw", ""),
            ("score", "0"),
        ],
    )
    request.path_params = {"id": str(item.id)}
    response = await edit(request)
    html = response.body.decode()
    check(
        "the change form refuses qty=-3 with a 400 naming the field",
        response.status == 400 and "Qty" in html and "&gt;= 0" in html,
        f"status={response.status}",
    )
    check("and the row is unchanged", await row_of(db, item.id) == before)

    add = admin._make_add_handler(config)
    response = await add(
        _post(
            "/admin/wbv-items/add/",
            [("name", "nul\x00name"), ("qty", "1"), ("rank", "1"), ("slug", "ok")],
        )
    )
    count = await db.query_val("SELECT count(*) FROM wbv_items")
    check(
        "the add form refuses a NUL with a 400",
        response.status == 400 and "U+0000" in response.body.decode(),
        f"status={response.status}",
    )
    check("and inserts nothing", count == 1, f"count={count}")

    save_list = admin._make_save_list_handler(config)
    try:
        response = await save_list(
            _post("/admin/wbv-items/save-list/", [(f"qty_{item.id}", "-4")])
        )
    except ValidationErrors as exc:
        response = exception_to_response(exc)
    body = json.loads(response.body)
    check(
        "list_editable refuses qty=-4 as a 400 with the errors map",
        response.status == 400 and "qty" in body.get("errors", {}),
        f"status={response.status} body={body}",
    )
    check("and the row is unchanged", await row_of(db, item.id) == before)

    response = await save_list(
        _post("/admin/wbv-items/save-list/", [(f"qty_{item.id}", "8")])
    )
    stored = await db.query_val("SELECT qty FROM wbv_items WHERE id = $1", item.id)
    check(
        "a valid list_editable value is stored as the value, not its list form",
        stored == 8,
        f"qty={stored!r} status={response.status}",
    )


async def test_database_checks(db: Database) -> None:
    print("\n=== the table holds the bounds for writers that skip the ORM ===")
    item = await seeded(db)
    names = {c.name for c in model_check_constraints(WbvItem)}
    check(
        "a CHECK is derived for each bounded column",
        {n.rsplit("_field_", 1)[0] for n in names if "_field_" in n}
        == {"wbv_items_name", "wbv_items_qty", "wbv_items_rank", "wbv_items_score"},
        f"{sorted(names)}",
    )
    for label, sql, column in (
        ("qty = -1", "UPDATE wbv_items SET qty = -1 WHERE id = $1", "qty"),
        ("rank = 0", "UPDATE wbv_items SET rank = 0 WHERE id = $1", "rank"),
        ("score = 11", "UPDATE wbv_items SET score = 11 WHERE id = $1", "score"),
        (
            "a 21-character name",
            "UPDATE wbv_items SET name = repeat('x', 21) WHERE id = $1",
            "name",
        ),
    ):
        try:
            await db.execute(sql, item.id)
            message = ""
        except DatabaseError as exc:
            message = str(exc)
        check(
            f"a raw {label} is refused by the {column} CHECK",
            f"wbv_items_{column}_field_" in message,
            message,
        )


def test_boundary_answer() -> None:
    print("\n=== the response boundary ===")
    try:
        WbvItem(name="x", qty=-1, rank=0)
        exc = None
    except ValidationErrors as caught:
        exc = caught
    response = exception_to_response(exc)
    body = json.loads(response.body)
    check(
        "ValidationErrors is a 400 whose errors map names every field",
        response.status == 400 and set(body.get("errors", {})) == {"qty", "rank"},
        f"{response.status} {body}",
    )


def test_serializers() -> None:
    print("\n=== request serializers ===")
    plan = WbvPlanSerializer(input_data={"plan": "pro", "seats": 5})
    check(
        "an unknown key is refused by name",
        not plan.is_valid() and plan.errors.get("seats") == "Unknown field",
        f"{plan.errors}",
    )
    passthrough = WbvPassThroughSerializer(input_data={"plan": "pro", "seats": 5})
    check("the opt-out passes it through", passthrough.is_valid())
    readonly = WbvItemSerializer(input_data={"id": 99, "name": "ok"})
    check(
        "a declared read-only key is known, and ignored",
        readonly.is_valid() and "id" not in readonly.validated_data,
        f"{readonly.errors}",
    )
    for label, payload, field in (
        ("the exclusive bound gt=0", {"name": "ok", "rank": 0}, "rank"),
        ("the model's pattern", {"name": "ok", "slug": "UPPER"}, "slug"),
        ("the abstract parent's bound", {"name": "ok", "score": 11}, "score"),
        ("a NUL", {"name": "a\x00"}, "name"),
        ("a model field not in `fields`", {"name": "ok", "label": "x"}, "label"),
    ):
        ser = WbvItemSerializer(input_data=payload)
        check(
            f"a ModelSerializer refuses {label}",
            not ser.is_valid() and field in ser.errors,
            f"{ser.errors}",
        )
    form = WbvItemForm(data={"name": "ok", "qty": "1", "slug": "UPPER"})
    check(
        "a ModelForm refuses what save() refuses",
        not form.is_valid() and "slug" in form.errors,
        f"{form.errors}",
    )


async def run() -> bool:
    test_engine_text_refusal()
    test_boundary_answer()
    test_serializers()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        # The one DDL of the file: whatever an earlier run left, then the table.
        await create_table_for_model(WbvItem, db=db, drop=True)
        await test_set_then_save(db)
        await test_queryset_writers(db)
        await test_loaddata(db)
        await test_admin_writers(db)
        await test_database_checks(db)
    finally:
        await db.execute("DROP TABLE IF EXISTS wbv_items CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
