#!/usr/bin/env python3
"""Two admin endpoints took a number from a request and just called ``int()``.

What was wrong:

The inline-row endpoint (``GET /admin/<model>/inline-row/?inline=…&index=N``)
read ``index = int(request.GET.get("index", "0"))``. ``?index=abc`` was an
uncaught ValueError — a 500 out of an endpoint whose job is to return one form
row — and ``?index=`` followed by sixty digits was accepted and rendered into
the row's field names. Nothing said what an index could be.

The permission checker (``POST /admin/permission-check/``) read
``user_id = int(form.get("user_id", "0"))`` with the same two outcomes, and it
never got that far: the line above it read ``request._form_data``, an attribute
``Request`` does not have and never had. Every POST to that endpoint was an
AttributeError. The parsed body is what ``form()`` returns — one list per field
name, because an HTML form may repeat a name — and the admin collapses that to
one value per name everywhere else it reads a submission.

Why it mattered: both are authenticated staff surfaces, so this is not an
anonymous attack, but a 500 is the platform failing to answer rather than
refusing, and the permission checker is the screen an administrator opens
precisely when they are trying to work out why a decision went the way it did.

The fix: the index is refused above DATA_UPLOAD_MAX_NUMBER_FIELDS — a row
beyond the number of fields a form body may carry is not a row any submission
could reach — and the user id above ``row_id_ceiling(User)``, the range of the
account table's key column. Both refuse through
``bounded_int``/``bounded_row_id``, so the answer is the platform's unified 400
naming the parameter, its value and the ceiling. The permission checker reads
the body it actually parsed.

What this proves: a non-numeric and an over-large value for each parameter are
refused with a 400 that names the parameter before the handler reaches the
database (a handler past the bound renders the row or fails further in — never
this refusal); an ordinary index is still accepted; and the
permission checker gets as far as its own form values rather than dying on an
attribute. Reverting either bound fails this file — the non-numeric cases raise
ValueError instead of HTTPException, and reverting the ``_form_data`` read
fails every permission-checker case with AttributeError.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. Its largest single input is a 4 096-character digit
string (4 KB), built one at a time and dropped.

Usage:
    uv run hyper-test admin_request_bounds
"""

# hyper-test: unit

import asyncio

from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.exceptions import HTTPException
from hyperdjango.models import Field, Model, row_id_ceiling
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, run_main

#: The largest single input this file builds.
MAX_INPUT_BYTES = 4096


class AdmBoundsRow(Model):
    class Meta:
        table = "adm_bounds_rows"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100, default="")


def _admin() -> HyperAdmin:
    app = HyperApp()
    admin = HyperAdmin(app, prefix="/admin")
    admin.register(AdmBoundsRow)
    return admin


def _get(query: str) -> Request:
    assert len(query) <= MAX_INPUT_BYTES + 64, "input over the file's own cap"
    return Request(
        method="GET", path="/admin/admboundsrow/inline-row/", query_string=query
    )


def _post(body: str) -> Request:
    assert len(body) <= MAX_INPUT_BYTES + 64, "input over the file's own cap"
    return Request(
        method="POST",
        path="/admin/permission-check/",
        headers={"content-type": "application/x-www-form-urlencoded"},
        body=body,
    )


def _refusal(handler, request) -> tuple[HTTPException | None, str]:
    """(the refusal, what happened instead).

    The two failure shapes the defects produced — ValueError out of ``int()``
    and AttributeError off a field that does not exist — are caught here so a
    revert reports every case as a failed check rather than ending the file on
    the first traceback.
    """
    try:
        asyncio.run(handler(request))
    except HTTPException as exc:
        return exc, ""
    except (ValueError, AttributeError, TypeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return None, "the handler ran instead"


def _assert_refused(label: str, handler, request, param: str) -> None:
    # The 400 naming the parameter IS the proof the bound answered first: a
    # handler that got past it renders the row or fails further in (this file
    # configures no database) — neither is this refusal.
    exc, instead = _refusal(handler, request)
    check(f"{label} is refused", exc is not None, instead)
    if exc is None:
        return
    check(f"{label} refuses with 400", exc.status_code == 400, str(exc.status_code))
    check(f"{label} names the parameter", f"'{param}'" in exc.detail, exc.detail)
    check(
        f"{label} maps the parameter in errors",
        exc.errors is not None and param in exc.errors,
        repr(exc.errors),
    )


def test_inline_row_index() -> None:
    admin = _admin()
    config = admin._models["admboundsrow"]
    handler = admin._make_inline_row_handler(config)

    _assert_refused("a non-numeric index", handler, _get("index=abc"), "index")
    _assert_refused(
        "an index past the form field ceiling",
        handler,
        _get("index=2000"),
        "index",
    )
    _assert_refused(
        "an index of four thousand digits",
        handler,
        _get("index=" + "9" * MAX_INPUT_BYTES),
        "index",
    )
    _assert_refused("a negative index", handler, _get("index=-1"), "index")

    # An ordinary index still reaches the inline lookup, which answers with an
    # empty fragment because this model declares no inlines.
    response = asyncio.run(handler(_get("inline=nothing&index=3")))
    check(
        "an ordinary index is still served",
        response.status == 200,
        str(response.status),
    )


def _selection_refusal(
    admin: HyperAdmin, selected: list[str]
) -> tuple[HTTPException | None, str]:
    try:
        admin._selected_row_ids(admin._models["admboundsrow"], selected)
    except HTTPException as exc:
        return exc, ""
    except (ValueError, TypeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return None, "the selection was accepted"


def _assert_selection_refused(
    label: str, admin: HyperAdmin, selected: list[str]
) -> None:
    exc, instead = _selection_refusal(admin, selected)
    check(f"{label} is refused", exc is not None, instead)
    if exc is None:
        return
    check(f"{label} refuses with 400", exc.status_code == 400, str(exc.status_code))
    check(f"{label} names the field", "'_selected'" in exc.detail, exc.detail)


def test_bulk_action_selected_ids() -> None:
    """The selection a bulk action receives is a list of row ids; the form can
    name anything, so each id is bounded once where the form is read and the
    action never sees a non-id."""
    admin = _admin()
    _assert_selection_refused("a non-numeric selected id", admin, ["abc"])
    _assert_selection_refused("a selected id past a bigint", admin, ["9" * 40])
    # One past the table's SERIAL key: a number the column cannot hold.
    _assert_selection_refused(
        "a selected id past the key column",
        admin,
        [str(row_id_ceiling(AdmBoundsRow) + 1)],
    )
    _assert_selection_refused("a negative selected id", admin, ["-5"])
    check(
        "an ordinary selection becomes integers",
        admin._selected_row_ids(admin._models["admboundsrow"], ["3", "17"]) == [3, 17],
        "the selection did not come back as row ids",
    )


def test_permission_check_user_id() -> None:
    admin = _admin()
    handler = admin._make_perm_check_handler()

    _assert_refused(
        "a non-numeric user_id",
        handler,
        _post("user_id=abc&perm=view&model_name=x"),
        "user_id",
    )
    _assert_refused(
        "a user_id past the identity column",
        handler,
        _post(f"user_id={row_id_ceiling(User) + 1}&perm=view&model_name=x"),
        "user_id",
    )
    _assert_refused(
        "a user_id of four thousand digits",
        handler,
        _post("user_id=" + "9" * MAX_INPUT_BYTES),
        "user_id",
    )


def test_permission_check_reads_the_body_it_parsed() -> None:
    """The refusal above can only happen if the form was read at all.

    ``request._form_data`` does not exist. Reading it raised AttributeError
    before any of this handler's own logic ran, so the proof that the body is
    now read is that a bad value in it is what comes back.
    """
    admin = _admin()
    handler = admin._make_perm_check_handler()
    exc, instead = _refusal(handler, _post("user_id=notanumber"))
    check(
        "the handler reached its own form values",
        isinstance(exc, HTTPException),
        instead or "the handler died before looking at the form",
    )


def main() -> bool:
    test_inline_row_index()
    test_permission_check_user_id()
    test_permission_check_reads_the_body_it_parsed()
    test_bulk_action_selected_ids()
    return finish()


if __name__ == "__main__":
    run_main(main)
