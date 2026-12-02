"""The generic admin can edit a JSON column without destroying it.

A ``dict`` field is a JSONB column, and the admin had no idea. Three things went
wrong at once, and every one of them was silent.

The widget mapping had no mapping branch, so a JSON column got a single-line
text input carrying ``str()`` of the dict — a Python repr, with single quotes
and ``True`` and ``None`` in it. Coercion had no mapping branch either, so
whatever came back was stored with ``str()``: the column took a repr that is not
JSON, or the write failed on it, depending on what the browser had been shown.

And a field listed in ``readonly_fields`` is rendered as text with no input, so
the browser posts nothing for it — which the save path read as an empty
submission and wrote as NULL. A form that DISPLAYED a value read-only was the
thing that emptied it, on an unrelated edit to another field.

That last one is not specific to JSON. Every readonly column on every model had
it; a JSON column is just where it costs a whole structure rather than one
string. The organizations layer had already worked around the pair with a save
hook that dropped its settings column from every submission.

This test drives the admin's own parse and write path against a live table: it
edits a row's name while the settings column is readonly, and edits the settings
column itself when it is not, then reads the row back.

Run: uv run hyper-test admin_json_column
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import _introspect_model
from hyperdjango.app import HyperApp
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.orgs.models import Organization
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

_STORED = {"theme": "dark", "limits": {"seats": 5}, "beta": True, "note": None}


class Workspace(TimestampMixin, Model):
    """A model with a JSON column, the way an application declares one."""

    class Meta:
        table = "admin_json_workspaces"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=200)
    settings: dict = Field(default={})


def test_a_json_column_gets_a_json_widget() -> None:
    fields = {f.name: f for f in _introspect_model(Workspace)}
    check(
        "the settings column is offered as a JSON field",
        fields["settings"].widget == "json",
        f"widget={fields['settings'].widget!r}",
    )
    check(
        "and the plain string column is still a text input",
        fields["name"].widget == "text",
        f"widget={fields['name'].widget!r}",
    )


def test_the_shipped_json_column_gets_it_too() -> None:
    """The organizations layer's settings column, which paid for this locally.

    It had a save hook dropping ``settings`` from every submission, because the
    generic form would otherwise have stored a string or a NULL there. The hook
    is gone; the column has to be offered as JSON by the same rule every other
    mapping column now is.
    """
    fields = {f.name: f for f in _introspect_model(Organization)}
    check(
        "the organization settings column is a JSON field",
        fields["settings"].widget == "json",
        f"widget={fields['settings'].widget!r}",
    )


def test_the_form_shows_json_not_a_python_repr(admin, config) -> None:
    rendered = admin._build_form_fields(config, values={"settings": _STORED})
    settings = next(f for f in rendered if f["name"] == "settings")
    check(
        "the form carries the column's JSON",
        settings["value"]
        == '{"theme":"dark","limits":{"seats":5},"beta":true,"note":null}',
        f"value={settings['value']!r}",
    )
    check(
        "so nothing a browser posts back is a Python repr",
        "'" not in settings["value"] and "True" not in settings["value"],
        f"value={settings['value']!r}",
    )


def test_invalid_json_is_a_form_error(admin, config) -> None:
    values, error = admin._parse_form_data(
        config, {"name": "Acme", "settings": "{not json"}
    )
    check(
        "a form error names the field",
        "Settings" in error,
        f"error={error!r}",
    )
    check("and nothing is written", values == {}, f"values={values!r}")

    values, error = admin._parse_form_data(
        config, {"name": "Acme", "settings": "[1,2]"}
    )
    check(
        "a JSON array is refused too — the column holds an object",
        "Settings" in error and "object" in error,
        f"error={error!r}",
    )


async def test_an_edit_round_trips_the_mapping(admin, config, db) -> None:
    row = Workspace(name="Acme", settings=_STORED)
    await row.save()

    values, error = admin._parse_form_data(
        config,
        {
            "name": "Acme Renamed",
            "settings": '{"theme": "light", "limits": {"seats": 9}}',
        },
    )
    check("the submission parses", error == "", f"error={error!r}")
    check(
        "the settings value is a mapping, not a string",
        isinstance(values.get("settings"), dict),
        f"settings={values.get('settings')!r}",
    )
    await admin._update_row(Workspace, row.id, dict(values))

    stored = await Workspace.objects.filter(id=row.id).first()
    check(
        "the row holds the edited mapping",
        stored.settings == {"theme": "light", "limits": {"seats": 9}},
        f"settings={stored.settings!r}",
    )
    check("and the edited name", stored.name == "Acme Renamed", stored.name)


async def test_a_readonly_column_survives_a_save(admin, readonly_config, db) -> None:
    """The headline: editing another field must not empty this one."""
    row = Workspace(name="Beta", settings=_STORED)
    await row.save()

    readonly = admin._effective_readonly(readonly_config)
    check(
        "settings is readonly on this form",
        readonly == {"settings"},
        f"readonly={readonly!r}",
    )

    # The browser posts nothing for a readonly field, because the form rendered
    # it as text with no input. This is that submission.
    values, error = admin._parse_form_data(
        readonly_config, {"name": "Beta Renamed"}, readonly
    )
    check("the submission parses", error == "", f"error={error!r}")
    check(
        "the readonly column is not in the write at all",
        "settings" not in values,
        f"values={sorted(values)}",
    )
    await admin._update_row(Workspace, row.id, dict(values))

    stored = await Workspace.objects.filter(id=row.id).first()
    check(
        "the readonly column still holds what it held",
        stored.settings == _STORED,
        f"settings={stored.settings!r}",
    )
    check("and the edit landed", stored.name == "Beta Renamed", stored.name)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(Workspace, db=db, drop=True)

        app = HyperApp("admin-json-probe")
        admin = HyperAdmin(app, require_auth=False)
        config = admin.register(Workspace, slug="workspaces")

        readonly_app = HyperApp("admin-json-readonly-probe")
        readonly_admin = HyperAdmin(readonly_app, require_auth=False)
        readonly_config = readonly_admin.register(
            Workspace, slug="workspaces_ro", readonly_fields=["settings"]
        )

        print("\n── what the form offers ──")
        test_a_json_column_gets_a_json_widget()
        test_the_shipped_json_column_gets_it_too()
        test_the_form_shows_json_not_a_python_repr(admin, config)

        print("\n── what it refuses ──")
        test_invalid_json_is_a_form_error(admin, config)

        print("\n── and what the row holds afterwards ──")
        await test_an_edit_round_trips_the_mapping(admin, config, db)
        await test_a_readonly_column_survives_a_save(
            readonly_admin, readonly_config, db
        )

        await db.execute("DROP TABLE IF EXISTS admin_json_workspaces")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
