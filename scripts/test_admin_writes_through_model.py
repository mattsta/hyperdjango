# hyper-test: db_isolated
"""HyperAdmin writes a model's rows through the model.

What was wrong. Every generic admin write was raw SQL: the add form's INSERT,
"save as new", the change form's UPDATE, the delete, the bulk delete action,
list_editable, and inline rows' INSERT/UPDATE/DELETE. The form values were
type-coerced and held to the per-field validators, and nothing else of the
model ran: no ``model_post_init`` (a model that normalizes a value on
construction stored it un-normalized), no custom-field storage (an
``EmailField`` column kept the domain as typed, an ``EncryptedField`` stored
plaintext), no ``pre_save``/``post_save``/``pre_delete``/``post_delete``
(receivers never heard of the write, and the query cache kept serving the old
rows), no TimestampMixin (``updated_at`` never moved on an edit, rows added
by the admin carried the database clock rather than the model's), a
``SoftDeleteMixin`` model's delete removed the row the mixin exists to keep,
and a ``VersionedMixin`` model's edit rewrote the current version in place.
The admin's reads showed soft-deleted rows and history versions beside live
ones. The M2M selection rewrite never moved its junction table's query-cache
version.

What the fix is. The add form and "save as new" construct the model from the
form and ``save()`` it; the change form, list_editable and inline edits read
the row in scope and ``FOR UPDATE``, set the form's values on the instance and
``save(update_fields=...)`` (a versioned model saves the whole new version);
the delete handler, the bulk delete action and inline deletes call the
instance's ``delete()``. The admin reads the rows the model reads (not
soft-deleted, current versions). All of it inside the admin's existing
transactions.

What this proves, over HTTP against a real database, as a superuser: an added
row is constructed (``model_post_init`` normalized it), its custom field is
stored in its column form, its timestamps are the model's, and ``post_save``
fired with ``created=True``; a refused value writes nothing; an edit moves
``updated_at``, stores the custom field's column form and fires
``post_save`` with ``created=False``; a delete of a soft-delete model marks the
row, keeps it, fires ``post_delete`` and drops it from the changelist; the
bulk delete action does the same; an edit of a versioned model keeps the
replaced version and the key, and a posted ``entity_id``/``version``/
``is_current`` is not the form's to set (before, the form carried the mixin's
bookkeeping as editable fields, and an edit that posted them blank forked a
new entity instead of versioning the old one — the bookkeeping columns are
now ``editable=False``); an inline row added on the change form is a
model save; an inline row the model refuses rolls the whole edit back, the
parent's change included.

Run: uv run hyper-test admin_writes_through_model
"""

import asyncio
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, BUILTIN_DELETE_ACTION, HyperAdmin
from hyperdjango.admin.fields import InlineConfig
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.fields import EmailField, create_field
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, VersionedMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.signals import post_delete, post_save
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core.model import BaseModel

DB_URL = isolated_database_url()

SECRET = "admin-writes-through-model-secret-0123456789"
PASSWORD = "admin-writes-through-model-password"
FORM = {"content-type": "application/x-www-form-urlencoded"}


class AwmThing(TimestampMixin, Model):
    class Meta:
        table = "awm_things"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)
    qty: int = Field(default=0, ge=0)
    contact: str = create_field(EmailField(), default="")

    def model_post_init(self, __context: object) -> None:
        """Names are stored trimmed and lower-case, whoever constructs one."""
        BaseModel.model_post_init(self, __context)
        if isinstance(self.name, str):
            canonical = self.name.strip().lower()
            if canonical != self.name:
                self.name = canonical


class AwmPart(TimestampMixin, Model):
    class Meta:
        table = "awm_parts"

    id: int = Field(primary_key=True, auto=True)
    thing_id: int = Field(foreign_key=AwmThing)
    label: str = Field(max_length=20)
    weight: int = Field(default=0, ge=0)


class AwmSoft(SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "awm_softs"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)


class AwmVer(VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "awm_vers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=40)


HEARD: list[tuple[str, str, bool]] = []


@post_save.connect
async def _heard_save(sender, instance, created, **kwargs) -> None:
    if sender in (AwmThing, AwmPart, AwmSoft, AwmVer):
        HEARD.append(("save", sender.__name__, bool(created)))


@post_delete.connect
async def _heard_delete(sender, instance, **kwargs) -> None:
    if sender in (AwmThing, AwmPart, AwmSoft, AwmVer):
        HEARD.append(("delete", sender.__name__, False))


async def row(db: Database, table: str, pk: int) -> dict[str, object] | None:
    found = await db.query_one(f"SELECT * FROM {table} WHERE id = $1", pk)
    return None if found is None else dict(found)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        for model in (AwmPart, AwmThing, AwmSoft, AwmVer):
            await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
        for model in (AwmThing, AwmPart, AwmSoft, AwmVer):
            await create_table_for_model(model, db=db)
        checker = PermissionChecker(db)
        root = await checker.create_user("awm-root", PASSWORD, is_superuser=True)
        await checker.set_global_role(root.id, "staff", True)

        app = HyperApp(title="admin-writes-through-model", debug=False)
        admin = HyperAdmin(app, prefix="/admin", secret_key=SECRET)
        admin.register(
            AwmThing,
            slug="awm-things",
            inlines=[InlineConfig(model_class=AwmPart, fields=["label", "weight"])],
        )
        admin.register(AwmSoft, slug="awm-softs")
        admin.register(AwmVer, slug="awm-vers")
        client = TestClient(app)
        client.post(
            "/admin/login/",
            data=f"username={root.username}&password={PASSWORD}",
            headers=FORM,
        )
        csrf = sign_data(
            f"csrf:{client._cookies.get(ADMIN_SESSION_COOKIE, '')}", SECRET
        )

        def post(path: str, fields: list[tuple[str, str]]):
            body = [("_csrf_token", csrf), *fields]
            return client.post(path, data=urlencode(body), headers=FORM)

        print("\n── add: the model is constructed and saved ──")
        HEARD.clear()
        resp = post(
            "/admin/awm-things/add/",
            [("name", "  Big Widget "), ("qty", "3"), ("contact", "Ann@EXAMPLE.Com")],
        )
        added = await db.query_one("SELECT * FROM awm_things ORDER BY id DESC LIMIT 1")
        check("the add form redirects", resp.status == 302, f"{resp.status}")
        check(
            "model_post_init normalized the added row",
            added is not None and added["name"] == "big widget",
            f"{added}",
        )
        check(
            "the custom field is stored in its column form",
            added is not None and added["contact"] == "Ann@example.com",
            f"{added}",
        )
        check(
            "TimestampMixin stamped the row with the model's single clock read",
            added is not None
            and added["created_at"] is not None
            and added["created_at"] == added["updated_at"],
            f"{added}",
        )
        check(
            "post_save fired for the add with created=True",
            HEARD == [("save", "AwmThing", True)],
            f"{HEARD}",
        )
        thing_id = added["id"] if added is not None else 0

        before = await db.query_val("SELECT count(*) FROM awm_things")
        resp = post("/admin/awm-things/add/", [("name", "neg"), ("qty", "-4")])
        check(
            "a value the model refuses is refused and nothing is written",
            resp.status == 400
            and await db.query_val("SELECT count(*) FROM awm_things") == before,
            f"{resp.status}",
        )

        print("\n── change: the instance is saved ──")
        HEARD.clear()
        stamp = added["updated_at"] if added is not None else None
        resp = post(
            f"/admin/awm-things/{thing_id}/",
            [("name", "big widget"), ("qty", "9"), ("contact", "Bob@EXAMPLE.Org")],
        )
        changed = await row(db, "awm_things", thing_id)
        check("the change form redirects", resp.status == 302, f"{resp.status}")
        check(
            "the change is written, custom field in its column form",
            changed is not None
            and changed["qty"] == 9
            and changed["contact"] == "Bob@example.org",
            f"{changed}",
        )
        check(
            "updated_at moved and created_at did not",
            changed is not None
            and stamp is not None
            and changed["updated_at"] > stamp
            and changed["created_at"] == added["created_at"],
            f"{changed}",
        )
        check(
            "post_save fired for the change with created=False",
            ("save", "AwmThing", False) in HEARD,
            f"{HEARD}",
        )

        print("\n── inline rows are model writes, inside the edit's transaction ──")
        HEARD.clear()
        resp = post(
            f"/admin/awm-things/{thing_id}/",
            [
                ("name", "big widget"),
                ("qty", "9"),
                ("contact", "Bob@example.org"),
                ("inline_awmpart-new-0-label", "bolt"),
                ("inline_awmpart-new-0-weight", "2"),
            ],
        )
        part = await db.query_one(
            "SELECT * FROM awm_parts WHERE thing_id = $1", thing_id
        )
        check(
            "a new inline row is created through the model",
            resp.status == 302
            and part is not None
            and part["created_at"] is not None
            and ("save", "AwmPart", True) in HEARD,
            f"{resp.status} {part} {HEARD}",
        )
        resp = post(
            f"/admin/awm-things/{thing_id}/",
            [
                ("name", "big widget"),
                ("qty", "11"),
                ("contact", "Bob@example.org"),
                ("inline_awmpart-new-0-label", "nut"),
                ("inline_awmpart-new-0-weight", "-1"),
            ],
        )
        after = await row(db, "awm_things", thing_id)
        parts = await db.query_val(
            "SELECT count(*) FROM awm_parts WHERE thing_id = $1", thing_id
        )
        check(
            "an inline row the model refuses rolls the whole edit back",
            resp.status >= 400
            and after is not None
            and after["qty"] == 9
            and parts == 1,
            f"{resp.status} qty={after and after['qty']} parts={parts}",
        )

        print("\n── delete of a soft-delete model marks the row ──")
        soft = AwmSoft(name="keep me")
        await soft.save(db=db)
        other = AwmSoft(name="bulk me")
        await other.save(db=db)
        HEARD.clear()
        resp = post(f"/admin/awm-softs/{soft.id}/delete/", [])
        kept = await row(db, "awm_softs", soft.id)
        check(
            "the delete handler soft-deletes: the row is kept, marked deleted",
            resp.status == 302
            and kept is not None
            and kept["is_deleted"] is True
            and kept["deleted_at"] is not None,
            f"{resp.status} {kept}",
        )
        check(
            "post_delete fired for it",
            ("delete", "AwmSoft", False) in HEARD,
            f"{HEARD}",
        )
        listing = client.get("/admin/awm-softs/").text()
        check(
            "the changelist no longer lists the deleted row",
            "keep me" not in listing and "bulk me" in listing,
        )
        resp = post(
            "/admin/awm-softs/",
            [("_action", BUILTIN_DELETE_ACTION), ("_selected", str(other.id))],
        )
        bulk = await row(db, "awm_softs", other.id)
        check(
            "the bulk delete action soft-deletes too",
            bulk is not None and bulk["is_deleted"] is True,
            f"{resp.status} {bulk}",
        )

        print("\n── change of a versioned model keeps the version it replaced ──")
        ver = AwmVer(name="first")
        await ver.save(db=db)
        resp = post(f"/admin/awm-vers/{ver.id}/", [("name", "second")])
        versions = [
            dict(r)
            for r in await db.query(
                "SELECT id, version, is_current, name FROM awm_vers "
                "WHERE entity_id = $1 ORDER BY version",
                ver.id,
            )
        ]
        check(
            "the entity keeps its key at version 2 and version 1 is kept",
            resp.status == 302
            and [
                (r["id"] == ver.id, r["version"], r["is_current"], r["name"])
                for r in versions
            ]
            == [(False, 1, False, "first"), (True, 2, True, "second")],
            f"{resp.status} {versions}",
        )
        resp = post(
            f"/admin/awm-vers/{ver.id}/",
            [
                ("name", "third"),
                ("entity_id", "999"),
                ("version", "7"),
                ("is_current", ""),
            ],
        )
        current = await row(db, "awm_vers", ver.id)
        check(
            "posted bookkeeping columns are not the form's: no fork, no version jump",
            current is not None
            and (
                current["entity_id"],
                current["version"],
                current["is_current"],
                current["name"],
            )
            == (ver.id, 3, True, "third")
            and await db.query_val("SELECT count(*) FROM awm_vers") == 3,
            f"{current}",
        )
        history_id = next((r["id"] for r in versions if not r["is_current"]), 0)
        resp = client.get(f"/admin/awm-vers/{history_id}/")
        check(
            "a history version is not opened as an editable row",
            resp.status == 404,
            f"{resp.status}",
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
