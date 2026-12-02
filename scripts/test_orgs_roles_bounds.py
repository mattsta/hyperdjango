#!/usr/bin/env python3
"""A membership write body cannot name an unbounded number of roles.

What was wrong: every organization write that carries roles —
``POST /orgs/{slug}/members``, ``POST /orgs/{slug}/invites``,
``PATCH /orgs/{slug}/members/{user_id}/roles`` — read the list straight out of
the body. ``RoleListField`` checks the SHAPE of that list (a list, of non-empty
strings) and says nothing about its length, so a body naming a hundred thousand
roles was a hundred thousand role grants attempted inside one request, each a
row the service writes and then reads back. The body itself is bounded by
MAX_BODY_SIZE, which at sixteen megabytes of short names is not a bound on
anything that matters here.

Why it mattered: this is a member-authenticated route. A member with permission
to invite one colleague could hand the membership write authority a work item
sized by their own body, inside a single transaction, holding a pooled
connection for the whole of it.

The fix: the count is bounded in ``_requested_roles``, the one helper every
write body's roles go through, BEFORE the list is copied — counting what the
ceiling exists to prevent is the work the ceiling exists to prevent. The
ceiling is REQUEST_MAX_IN_LIST, because that is what these names become: the
right-hand side of one statement. ``set_member_roles`` was reading
``list(payload["roles"])`` directly and now goes through the same helper, so
there is one place to change and not four.

What this proves: an ordinary role list passes through unchanged, an omitted
one still yields the default set, an explicitly empty one still means no roles,
and a list one entry past the ceiling is refused with the unified 400 naming
the field, its length and the maximum — before the list is copied (the list
handed in may be counted but trips a wire when walked, and a copy walks it).
The ceiling is read from the setting, so lowering it in settings
refuses at the lower number. Reverting the bound fails this file: the
over-long list comes back as a list.

Peak RSS: the full suite's run JSON reports 0 MB across 1 sample — the file
holds nothing the sampler can see. Its largest single input is a list of 1 001
short strings (about 60 KB), built once and dropped.

Usage:
    uv run hyper-test orgs_roles_bounds
"""

# hyper-test: unit

from unittest.mock import patch

from hyperdjango.conf import DEFAULTS, clear_settings_cache
from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import max_in_list
from hyperdjango.orgs.routes import _DEFAULT_ROLES, _requested_roles
from hyperdjango.orgs.serializers import RoleListField
from hyperdjango.testkit import check, finish, run_main


class WorkLeaked(Exception):
    """Raised by this file's tripwire when the list was walked — copied —
    before it was counted. Reported as a failed check, never allowed to end
    the file."""


class Uncopyable(list[str]):
    """A role list that may be counted but not walked: copying it is the work
    the ceiling refuses before, so a walk is the regression, caught by
    condition rather than by how long it took."""

    def __iter__(self):
        raise WorkLeaked("the list was walked (copied) before it was counted")


def _call(
    payload: dict[str, object],
) -> tuple[list[str] | None, HTTPException | None, str]:
    """(the roles, the refusal, the work that leaked past the ceiling)."""
    try:
        roles = _requested_roles(payload)
    except HTTPException as exc:
        return None, exc, ""
    except WorkLeaked as leak:
        return None, None, str(leak)
    return roles, None, ""


def test_ordinary_bodies_are_unchanged() -> None:
    roles, exc, _leaked = _call({"roles": ["owner", "member"]})
    check("an ordinary role list passes", exc is None, str(exc))
    check("unchanged", roles == ["owner", "member"], repr(roles))

    roles, exc, _leaked = _call({})
    check(
        "an omitted list yields the default set", roles == _DEFAULT_ROLES, repr(roles)
    )

    roles, exc, _leaked = _call({"roles": []})
    check("an explicitly empty list means no roles", roles == [], repr(roles))


def test_a_list_past_the_ceiling_is_refused() -> None:
    try:
        list(Uncopyable(["owner"]))
        wired = False
    except WorkLeaked:
        wired = True
    check("the tripwire fires on a copy (so its silence below means something)", wired)
    hi = max_in_list()
    names = [f"r{i}" for i in range(hi + 1)]
    roles, exc, leaked = _call({"roles": Uncopyable(names)})
    check(
        "a list past the ceiling is refused, counted before it is copied",
        exc is not None,
        leaked or f"returned a list of {0 if roles is None else len(roles)} names",
    )
    if exc is None:
        return
    check("refused with 400", exc.status_code == 400, str(exc.status_code))
    check("names the field", "'roles'" in exc.detail, exc.detail)
    check("names the maximum", str(hi) in exc.detail, exc.detail)
    check(
        "maps the field in errors",
        exc.errors is not None and "roles" in exc.errors,
        repr(exc.errors),
    )

    at_the_ceiling, exc_at, _leaked = _call({"roles": names[:hi]})
    check("a list AT the ceiling still passes", exc_at is None, str(exc_at))
    check(
        "with every name it carried",
        at_the_ceiling is not None and len(at_the_ceiling) == hi,
        repr(None if at_the_ceiling is None else len(at_the_ceiling)),
    )


def test_the_ceiling_comes_from_the_setting() -> None:
    """Lower REQUEST_MAX_IN_LIST and the refusal moves with it."""
    with patch.dict(DEFAULTS, {"REQUEST_MAX_IN_LIST": 3}):
        clear_settings_cache()
        roles, exc, _leaked = _call({"roles": ["a", "b", "c", "d"]})
        check(
            "a lowered ceiling refuses at the lower number",
            exc is not None,
            f"returned a list of {0 if roles is None else len(roles)} names",
        )
        if exc is not None:
            check("and says which number", "3" in exc.detail, exc.detail)
    clear_settings_cache()
    roles, exc, _leaked = _call({"roles": ["a", "b", "c", "d"]})
    check("and the default ceiling is back", exc is None, str(exc))


def test_the_field_itself_bounds_the_count() -> None:
    """A consumer that builds the serializer directly, skipping the routes
    layer, is bounded by the field — the ceiling has one home per surface."""
    field = RoleListField()
    ceiling = max_in_list()
    ok = field.to_internal_value(["member"] * ceiling)
    check("a list at the ceiling is accepted by the field", len(ok) == ceiling)
    refused = False
    try:
        field.to_internal_value(["member"] * (ceiling + 1))
    except ValueError as exc:
        refused = str(ceiling) in str(exc)
    check(
        "a list one past the ceiling is refused by the field, naming the ceiling",
        refused,
        "the field accepted a list past the ceiling",
    )


def main() -> bool:
    test_ordinary_bodies_are_unchanged()
    test_a_list_past_the_ceiling_is_refused()
    test_the_ceiling_comes_from_the_setting()
    test_the_field_itself_bounds_the_count()
    return finish()


if __name__ == "__main__":
    run_main(main)
