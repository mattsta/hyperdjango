"""A permission check reads the principal's typed surface, not a mapping.

``request.user`` is one of four types, and the guard names them in
``guard/principals.py``: ``User`` (an ORM row), ``SessionUser`` (a session dict
behind a typed face), ``AnonymousUser``, and the organizations package's
``OrgPrincipal``. All four answer ``is_authenticated``, ``in_group`` and
``has_perm``, which is the whole reason a reader is not supposed to branch on
type.

Two readers branched anyway, by asking a principal a dict question:

  - ``rest.ModelPermission.has_permission`` did
    ``request.user.get("permissions", set())``. ``User`` has no ``get`` — a
    model instance is not a mapping — so a ``User`` on the request raised
    ``AttributeError`` out of the permission check, which the framework turns
    into a 500. Nothing in the test suite put a ``User`` there, so it stood.
    It also skipped both superuser bypasses: ``User.has_perm`` grants
    everything when the ``is_superuser`` column is set, and ``SessionUser``
    does the same for the ``superuser`` group, so a superuser was refused by
    this class while every other permission surface admitted them.
  - four ``Require`` factories read session-only keys (``field_access``,
    ``is_banned``, ``is_muted``, and the caller-named fallback flag) with
    ``user.get(...)``, which raised on a ``User`` in the same way. Those keys
    genuinely only exist on a session, so they go through one helper that says
    so and answers the default for a principal that carries no session.

Separately, ``Require.staff()`` denied with ``FORBIDDEN``, leaving
``DenyReason.NOT_STAFF`` with no producer at all. The denial counter is labelled
by reason, so every guard refusal arrived as ``forbidden`` and an operator could
not tell a routine "not staff" on an admin surface from a resource refusal worth
looking at.

This test puts each of the four principal types through ``ModelPermission`` and
through ``Require.staff()``, and asserts the answer rather than the absence of
an exception: granted where the grant exists, refused where it does not, the
superuser bypasses honoured, and the staff refusal carrying ``NOT_STAFF`` with
its 403 intact. Reverting either read fails with ``AttributeError`` on the
``User`` cases and fails the superuser checks; reverting the reason fails the
label check.

Run: uv run hyper-test principal_reads_are_typed
"""

# hyper-test: unit

import asyncio
from dataclasses import dataclass, field

from hyperdjango.auth.user import AnonymousUser, SessionUser, User
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import (
    DenyReason,
    GuardContext,
    GuardDenial,
    GuardRequirement,
)
from hyperdjango.models import Field as ModelField
from hyperdjango.models import Model
from hyperdjango.orgs.principal import OrgPrincipal
from hyperdjango.rest import ModelPermission
from hyperdjango.testkit import check, finish, run_main

PERM = "view_principalproberow"


class PrincipalProbeRow(Model):
    """A model whose only job is to name the model the permission is derived from
    (``model_perm_name``: the class name, lowercased)."""

    class Meta:
        table = "principal_probe_rows"
        managed = False

    id: int = ModelField(primary_key=True, auto=True)


@dataclass
class FakeRequest:
    user: object
    method: str = "GET"
    path: str = "/probe"
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class FakeView:
    model: type = PrincipalProbeRow


def _granted(user: object) -> bool | str:
    """The permission answer, or the text of the error a caller would have got.

    A permission check must ANSWER — yes or no — for every principal type the
    guard admits. Reporting the error as a value instead of letting it propagate
    is what lets the checks below judge each type on its own and say which one
    could not be answered, rather than the first failure ending the run.
    """
    try:
        return asyncio.run(
            ModelPermission().has_permission(FakeRequest(user=user), FakeView())
        )
    except AttributeError as exc:
        return f"raised AttributeError: {exc}"


def _evaluated(requirement: GuardRequirement, user: object) -> object:
    """The requirement's verdict, or the error text — same discipline as above."""
    try:
        return asyncio.run(
            requirement.evaluate_fn(FakeRequest(user=user), GuardContext())
        )
    except AttributeError as exc:
        return f"raised AttributeError: {exc}"


def _staff_denial(user: object) -> object:
    return _evaluated(Require.staff(), user)


def _user_row(user_id: int, username: str, *, superuser: bool = False) -> User:
    """A hydrated ORM user row — the principal type that used to raise here."""
    return User(
        id=user_id,
        username=username,
        email=f"{username}@example.com",
        password_hash="unused",
        is_superuser=superuser,
    )


def test_a_session_user_is_read_through_has_perm() -> None:
    holder = SessionUser({"id": 1, "username": "holder", "permissions": [PERM]})
    other = SessionUser({"id": 2, "username": "other", "permissions": ["view_other"]})
    check("session.a holder of the permission is granted", _granted(holder) is True, "")
    check("session.a user without it is refused", _granted(other) is False, "")

    root = SessionUser({"id": 3, "username": "root", "groups": ["superuser"]})
    check(
        "session.a superuser is granted without holding the permission",
        _granted(root) is True,
        "",
    )


def test_an_orm_user_does_not_raise() -> None:
    """The headline: a User on the request is a supported principal."""
    plain = _granted(_user_row(10, "plain"))
    check(
        "orm.a User with no permissions is refused, not an error",
        plain is False,
        repr(plain),
    )

    root = _granted(_user_row(11, "root", superuser=True))
    check(
        "orm.and the is_superuser column is the bypass it is everywhere else",
        root is True,
        repr(root),
    )


def test_anonymous_and_an_org_principal_are_refused() -> None:
    check("anon.AnonymousUser is refused", _granted(AnonymousUser()) is False, "")

    principal = OrgPrincipal(
        org_id=7, user_id=None, scopes=frozenset({"*"}), via="api_key"
    )
    check(
        "org.an API-key principal holds no platform permission",
        _granted(principal) is False,
        "",
    )


def test_a_view_with_no_model_still_answers() -> None:
    @dataclass
    class ModellessView:
        model: type | None = None

    allowed = asyncio.run(
        ModelPermission().has_permission(
            FakeRequest(user=AnonymousUser()), ModellessView()
        )
    )
    check("modelless.a view with no model is not gated on a permission", allowed, "")


def test_the_staff_refusal_says_it_is_about_staff() -> None:
    denial = _staff_denial(SessionUser({"id": 1, "username": "nobody"}))
    check("staff.a non-staff caller is refused", denial is not None, repr(denial))
    check(
        "staff.and the reason is NOT_STAFF, not a generic forbidden",
        isinstance(denial, GuardDenial) and denial.reason is DenyReason.NOT_STAFF,
        repr(denial),
    )
    check(
        "staff.which still carries 403",
        isinstance(denial, GuardDenial) and denial.effective_status == 403,
        repr(denial),
    )
    check(
        "staff.and the metric label is the reason's own value",
        isinstance(denial, GuardDenial) and denial.reason.value == "not_staff",
        repr(denial),
    )

    member = SessionUser({"id": 2, "username": "ops", "groups": ["staff"]})
    check("staff.a member of the staff group passes", _staff_denial(member) is None, "")


def test_the_session_only_requirements_survive_an_orm_user() -> None:
    """field_access / not_banned / not_muted read keys only a session carries."""
    row = _user_row(12, "rowuser")

    banned = _evaluated(Require.not_banned(), row)
    check(
        "session-keys.not_banned admits a User carrying no ban flag",
        banned is None,
        repr(banned),
    )

    muted = _evaluated(Require.not_muted(), row)
    check(
        "session-keys.not_muted admits it too",
        muted is None,
        repr(muted),
    )

    access = _evaluated(Require.field_access("salary", "employee"), row)
    check(
        "session-keys.field_access refuses a User, closed, rather than erroring",
        isinstance(access, GuardDenial) and access.reason is DenyReason.FORBIDDEN,
        repr(access),
    )

    session = SessionUser(
        {
            "id": 13,
            "username": "editor",
            "field_access": {"employee": {"salary": "writable"}},
        }
    )
    granted = _evaluated(Require.field_access("salary", "employee"), session)
    check(
        "session-keys.and a session that carries the grant still passes",
        granted is None,
        repr(granted),
    )


def main() -> bool:
    print("\n── ModelPermission, one type at a time ──")
    test_a_session_user_is_read_through_has_perm()
    test_an_orm_user_does_not_raise()
    test_anonymous_and_an_org_principal_are_refused()
    test_a_view_with_no_model_still_answers()

    print("\n── the staff refusal ──")
    test_the_staff_refusal_says_it_is_about_staff()

    print("\n── the session-only requirements ──")
    test_the_session_only_requirements_survive_an_orm_user()
    return finish()


if __name__ == "__main__":
    run_main(main)
