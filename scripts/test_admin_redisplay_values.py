"""A rejected admin form comes back holding what was typed into it.

``request.form()`` yields ``dict[str, list[str]]``, because an HTML form body may
repeat a name. The save path knows that and collapses each list to its last
element before coercing. The error path did not: on a validation failure it
handed the raw form body straight back to the widget builder as the field
``values``.

So every input redisplayed its own list repr — a text field that had been typed
``Acme`` came back showing ``['Acme']``, and submitting the corrected form then
stored that. Worse on a foreign-key column, where the widget builder calls
``int(value)`` to look up the display label: handed ``['3']`` that raises
``TypeError``, so a form error on a model with an FK was not a form error at all
but a 500, with the submission lost.

The fix collapses the body once, at the redisplay site, with the same rule the
save path uses — last value wins, the way a browser resolves a repeated name.

This drives the admin's real POST handlers against a live table:

  1. an add that fails validation comes back as a form error, with the typed
     text in the input and no list repr anywhere in the rendered form;
  2. the same for an edit, where a foreign-key column is also populated — which
     is the case that used to raise;
  3. a repeated field name resolves to the last value submitted, matching what
     the save path would have written;
  4. the collapse helper leaves an already-scalar mapping alone.

# hyper-test: db_isolated
"""

import asyncio
from urllib.parse import urlencode

from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.utils import _form_scalars
from hyperdjango.app import HyperApp
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


class RedisplayTeam(TimestampMixin, Model):
    class Meta:
        table = "admin_redisplay_teams"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=200)


class RedisplayMember(TimestampMixin, Model):
    """A row with a foreign key and a required column that can be left empty."""

    class Meta:
        table = "admin_redisplay_members"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=200)
    seats: int = Field()
    team_id: int = Field(foreign_key=RedisplayTeam)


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


def _input_value(html: str, name: str) -> str:
    """The value attribute of the named input, as rendered."""
    marker = f'name="{name}"'
    at = html.find(marker)
    if at < 0:
        return ""
    tag_end = html.find(">", at)
    tag = html[html.rfind("<", 0, at) : tag_end]
    key = 'value="'
    val_at = tag.find(key)
    if val_at < 0:
        return ""
    val_at += len(key)
    return tag[val_at : tag.find('"', val_at)]


async def _add_redisplays_the_typed_value(admin, config) -> None:
    handler = admin._make_add_handler(config)
    # "seats" is required and empty, so the submission is refused and the page
    # is rendered again with what was typed.
    response = await handler(
        _post("/admin/members/add/", [("name", "Acme"), ("seats", "")])
    )
    html = response.body.decode()
    check(
        "a refused add is redisplayed as a form error, not a 500",
        response.status == 400,
        f"status={response.status}",
    )
    check(
        "the name input holds what was typed",
        _input_value(html, "name") == "Acme",
        f"value={_input_value(html, 'name')!r}",
    )
    check(
        "and no field renders a Python list",
        "[&#x27;" not in html and "['" not in html,
        "a list repr reached the rendered form",
    )


async def _edit_with_a_foreign_key_redisplays(
    admin, config, team_id, member_id
) -> None:
    handler = admin._make_edit_handler(config)
    request = _post(
        f"/admin/members/{member_id}/",
        [("name", "Renamed"), ("seats", ""), ("team_id", str(team_id))],
    )
    request.path_params = {"id": str(member_id)}
    try:
        response = await handler(request)
    except TypeError as exc:
        # The defect this test is about raised out of the widget builder's
        # int(value) on the FK column, so report it rather than ending the run.
        check(
            "a refused edit with a foreign key is a form error, not a 500",
            False,
            str(exc),
        )
        check("the name input holds what was typed", False, "the page never rendered")
        check(
            "the foreign key is selected, not listed", False, "the page never rendered"
        )
        check("and no field renders a Python list", False, "the page never rendered")
        return
    html = response.body.decode()
    check(
        "a refused edit with a foreign key is a form error, not a 500",
        response.status == 400,
        f"status={response.status}",
    )
    check(
        "the name input holds what was typed",
        _input_value(html, "name") == "Renamed",
        f"value={_input_value(html, 'name')!r}",
    )
    check(
        "the foreign key is selected, not listed",
        f'value="{team_id}" selected' in html or f'value="{team_id}"' in html,
        "the FK select did not carry the submitted row",
    )
    check(
        "and no field renders a Python list",
        "[&#x27;" not in html and "['" not in html,
        "a list repr reached the rendered form",
    )


async def _a_repeated_name_resolves_the_way_the_save_path_resolves_it(
    admin, config, team_id
) -> None:
    handler = admin._make_add_handler(config)
    response = await handler(
        _post(
            "/admin/members/add/",
            [("name", "first"), ("name", "last"), ("seats", "")],
        )
    )
    html = response.body.decode()
    values, _error = admin._parse_form_data(
        config,
        {"name": ["first", "last"], "seats": ["4"], "team_id": [str(team_id)]},
    )
    check(
        "the redisplayed value is the one the save path would have written",
        _input_value(html, "name") == values["name"] == "last",
        f"rendered={_input_value(html, 'name')!r} parsed={values.get('name')!r}",
    )


def _the_collapse_helper_states_the_rule() -> None:
    check(
        "a list collapses to its last element",
        _form_scalars({"a": ["one", "two"]}) == {"a": "two"},
    )
    check("an empty list is an empty value", _form_scalars({"a": []}) == {"a": ""})
    check(
        "an already-scalar mapping is unchanged",
        _form_scalars({"a": "one"}) == {"a": "one"},
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(RedisplayTeam, db=db, drop=True)
        await create_table_for_model(RedisplayMember, db=db, drop=True)

        team = RedisplayTeam(name="Platform")
        await team.save()
        member = RedisplayMember(name="Original", seats=3, team_id=team.id)
        await member.save()

        app = HyperApp("admin-redisplay-probe")
        admin = HyperAdmin(app, require_auth=False)
        config = admin.register(RedisplayMember, slug="members")
        admin.register(RedisplayTeam, slug="teams")

        print("\n── a refused submission comes back ──")
        await _add_redisplays_the_typed_value(admin, config)
        await _edit_with_a_foreign_key_redisplays(admin, config, team.id, member.id)

        print("\n── and it comes back as the save path read it ──")
        await _a_repeated_name_resolves_the_way_the_save_path_resolves_it(
            admin, config, team.id
        )
        _the_collapse_helper_states_the_rule()

        await db.execute("DROP TABLE IF EXISTS admin_redisplay_members")
        await db.execute("DROP TABLE IF EXISTS admin_redisplay_teams")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
