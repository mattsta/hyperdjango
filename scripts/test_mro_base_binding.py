#!/usr/bin/env python3
# hyper-test: unit
"""A mixin resolved at class creation reaches exactly what ``super()`` reached.

Run: uv run hyper-test mro_base_binding

What was wrong
--------------
A zero-argument ``super()`` compiles to a ``__class__`` free variable, and the
closure cell holding it is one object every thread in the process shares — a
contended reference count on every call, with no way to pin it. The mixins on
this platform's request path used one: ``PublicIDMixin.save`` on every write of
a model with an opaque id, ``LoginRequiredMixin.dispatch`` and
``PermissionRequiredMixin.dispatch`` on every request to a guarded view, and
``NestedViewSetMixin.get_queryset`` on every request to a nested route.

A method on a concrete class can simply name its base. A mixin cannot: which
implementation follows it is decided by the MRO of whatever class it was
composed into, and naming one base statically would SKIP a third mixin that
composed itself in between — a silent behaviour change rather than a slow one.
So the successor is resolved at class creation, where the MRO is already final,
into a private slot per (mixin, method) pair.

What this proves
----------------
* The helper binds the implementation that follows the mixin, not the first one
  it finds and not the one on the mixin itself; a second mixin in the same MRO
  gets its own slot; a composition with nothing after the mixin binds nothing.
* DIAMOND: a model composing ``PublicIDMixin`` with another mixin that also
  wraps ``save`` runs BOTH, in MRO order, and ends at the base — which is what
  a static ``Model.save`` would have broken. The public id is still generated.
* DIAMOND, the real one: a session model composing ``SignedSessionMixin`` AND
  ``PublicIDMixin`` — the composition an application with opaque session ids
  writes — runs both wrappers and reaches the model's own save exactly once,
  in BOTH listing orders, each mixin binding whichever of the two the order
  put below it.
* DIAMOND: a view composing both dispatch mixins runs both guards, in MRO
  order, before the view's own dispatch, and each guard still short-circuits.
* The nested-route mixin still narrows the base queryset by the parent's id.

Reverting any conversion to ``super()`` leaves these green — they are the
behaviour half. The shape half is ``test_no_super_on_request_paths.py``, which
fails. Reverting the BINDING (making the mixin name one base statically) fails
the diamond checks here by naming the mixin that was skipped.

Measured peak RSS: 168 MB.
"""

import asyncio

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.mrobind import bind_mro_successor
from hyperdjango.public_id import IDStrategy, PublicIDMixin
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.rest import (
    MissingPathParameterError,
    ModelSerializer,
    NestedViewSetMixin,
    ViewSet,
)
from hyperdjango.signing import SignedSessionMixin, SigningKey
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import LoginRequiredMixin, PermissionRequiredMixin, View

ALPHABET = "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"
SESSION_SECRET = "mro-binding-session-secret-0123456789"

#: Every call any of the compositions below makes, in the order it was made.
TRACE: list[str] = []


# ── The helper itself ─────────────────────────────────────────────────────────


class _Bottom:
    def speak(self) -> str:
        return "bottom"


class _Middle(_Bottom):
    def speak(self) -> str:
        return "middle"


class _Owner:
    """Stands in for a mixin: it wants whatever follows it on the MRO."""

    def speak(self) -> str:
        return "owner"


def test_helper_binds_the_successor() -> None:
    class Composed(_Owner, _Middle):
        pass

    bind_mro_successor(Composed, _Owner, "speak", "_base_speak")
    check(
        "binds the class after the owner, not the owner's own",
        Composed.__dict__.get("_base_speak") is _Middle.__dict__["speak"],
        f"{Composed.__dict__.get('_base_speak')}",
    )

    class Deeper(_Owner, _Bottom):
        pass

    bind_mro_successor(Deeper, _Owner, "speak", "_base_speak")
    check(
        "a different composition binds a different successor",
        Deeper.__dict__.get("_base_speak") is _Bottom.__dict__["speak"],
    )

    class Alone(_Owner):
        pass

    bind_mro_successor(Alone, _Owner, "speak", "_base_speak")
    check(
        "nothing is bound when the MRO has no successor",
        "_base_speak" not in Alone.__dict__,
    )

    class Unrelated:
        pass

    bind_mro_successor(Unrelated, _Owner, "speak", "_base_speak")
    check(
        "nothing is bound when the owner is not on the MRO",
        "_base_speak" not in Unrelated.__dict__,
    )


# ── The public-id write, with and without a mixin in between ─────────────────


class _StubbedWriteBase(TimestampMixin):
    """A model base whose ``save`` writes nothing, so no database is needed."""

    class Meta:
        abstract = True

    async def save(self, db=None, *, update_fields=None, _using=None):
        TRACE.append("base.save")
        return self


class _AuditMixin:
    """Another mixin that wraps ``save`` — what a static base would skip."""

    async def save(self, db=None, *, update_fields=None, _using=None):
        TRACE.append("audit.save")
        return await super().save(db=db, update_fields=update_fields, _using=_using)


class _PlainRow(PublicIDMixin, _StubbedWriteBase):
    class Meta:
        table = "mro_binding_plain_row"

    class PublicIDConfig:
        alphabet = ALPHABET
        strategy = IDStrategy.RANDOM
        entropy_bytes = 8

    id: int = Field(primary_key=True, auto=True)


class _DiamondRow(PublicIDMixin, _AuditMixin, _StubbedWriteBase):
    class Meta:
        table = "mro_binding_diamond_row"

    class PublicIDConfig:
        alphabet = ALPHABET
        strategy = IDStrategy.RANDOM
        entropy_bytes = 8

    id: int = Field(primary_key=True, auto=True)


def test_public_id_mixin_reaches_the_composed_base() -> None:
    check(
        "a plain composition binds the model's own save",
        _PlainRow.__dict__.get("_public_id_base_save")
        is _StubbedWriteBase.__dict__["save"],
    )
    check(
        "a diamond binds the mixin that sits between, not the model's save",
        _DiamondRow.__dict__.get("_public_id_base_save")
        is _AuditMixin.__dict__["save"],
        "naming Model.save statically would skip the audit mixin entirely",
    )

    TRACE.clear()
    row = _PlainRow(id=1)
    asyncio.run(row.save())
    check("the plain composition reaches the base", TRACE == ["base.save"], f"{TRACE}")
    check("the plain row got a public id", bool(row.public_id), f"{row.public_id!r}")

    TRACE.clear()
    diamond = _DiamondRow(id=2)
    asyncio.run(diamond.save())
    check(
        "the diamond runs both, in MRO order",
        TRACE == ["audit.save", "base.save"],
        f"{TRACE}",
    )
    check(
        "the diamond row got a public id",
        bool(diamond.public_id),
        f"{diamond.public_id!r}",
    )


# ── The session write, composed with the public-id write ─────────────────────
#
# A session model is where the two model mixins actually meet: an application
# that gives its sessions opaque ids composes both, and the composition order
# is the application's choice. Whichever order it picks, both wrappers have to
# run and the write has to end at the model's own save — which is exactly what
# naming one base statically would have broken.


class _SignedPlainRow(SignedSessionMixin, _StubbedWriteBase):
    class Meta:
        table = "mro_binding_signed_plain"

    class TokenConfig:
        keys = [SigningKey(secret=SESSION_SECRET, version=1)]

    id: int = Field(primary_key=True, auto=True)


class _SignedThenIdRow(SignedSessionMixin, PublicIDMixin, _StubbedWriteBase):
    class Meta:
        table = "mro_binding_signed_then_id"

    class TokenConfig:
        keys = [SigningKey(secret=SESSION_SECRET, version=1)]

    class PublicIDConfig:
        alphabet = ALPHABET
        strategy = IDStrategy.RANDOM
        entropy_bytes = 8

    id: int = Field(primary_key=True, auto=True)


class _IdThenSignedRow(PublicIDMixin, SignedSessionMixin, _StubbedWriteBase):
    class Meta:
        table = "mro_binding_id_then_signed"

    class TokenConfig:
        keys = [SigningKey(secret=SESSION_SECRET, version=1)]

    class PublicIDConfig:
        alphabet = ALPHABET
        strategy = IDStrategy.RANDOM
        entropy_bytes = 8

    id: int = Field(primary_key=True, auto=True)


class _SignedAuditRow(SignedSessionMixin, _AuditMixin, _StubbedWriteBase):
    class Meta:
        table = "mro_binding_signed_audit"

    class TokenConfig:
        keys = [SigningKey(secret=SESSION_SECRET, version=1)]

    id: int = Field(primary_key=True, auto=True)


def test_signed_session_mixin_reaches_the_composed_base() -> None:
    check(
        "a plain composition binds the model's own save",
        _SignedPlainRow.__dict__.get("_signed_session_base_save")
        is _StubbedWriteBase.__dict__["save"],
    )
    check(
        "listed first, the session mixin binds the public-id mixin's save",
        _SignedThenIdRow.__dict__.get("_signed_session_base_save")
        is PublicIDMixin.__dict__["save"],
        "naming Model.save statically would skip the public id entirely",
    )
    check(
        "and the public-id mixin below it binds the model's save",
        _SignedThenIdRow.__dict__.get("_public_id_base_save")
        is _StubbedWriteBase.__dict__["save"],
    )
    check(
        "listed second, it binds the model's save instead",
        _IdThenSignedRow.__dict__.get("_signed_session_base_save")
        is _StubbedWriteBase.__dict__["save"],
    )
    check(
        "and the public-id mixin above it binds the session mixin's save",
        _IdThenSignedRow.__dict__.get("_public_id_base_save")
        is SignedSessionMixin.__dict__["save"],
    )

    TRACE.clear()
    plain = _SignedPlainRow(id=1)
    asyncio.run(plain.save())
    check(
        "the plain session write reaches the base", TRACE == ["base.save"], f"{TRACE}"
    )
    check("and minted a token on the way", bool(plain.token), f"{plain.token!r}")

    for label, row in (
        ("session first", _SignedThenIdRow(id=2)),
        ("public id first", _IdThenSignedRow(id=3)),
    ):
        TRACE.clear()
        asyncio.run(row.save())
        check(
            f"{label}: the write ends at the model's own save, once",
            TRACE == ["base.save"],
            f"{TRACE}",
        )
        check(f"{label}: the session mixin ran", bool(row.token), f"{row.token!r}")
        check(
            f"{label}: the public-id mixin ran",
            bool(row.public_id),
            f"{row.public_id!r}",
        )

    TRACE.clear()
    audited = _SignedAuditRow(id=4)
    asyncio.run(audited.save())
    check(
        "a mixin between the session mixin and the model still runs, in order",
        TRACE == ["audit.save", "base.save"],
        f"{TRACE}",
    )
    check("and the token was still minted", bool(audited.token), f"{audited.token!r}")


# ── The two view mixins, stacked ─────────────────────────────────────────────


class _TracingView(View):
    async def dispatch(self, request, **kwargs):
        TRACE.append("view.dispatch")
        return Response.json({"ok": True})


class _GuardedView(LoginRequiredMixin, PermissionRequiredMixin, _TracingView):
    permission_required = "edit_user"
    login_url = "/login"


def _request(user: object) -> Request:
    return Request(
        method="GET",
        path="/guarded",
        headers=CaseInsensitiveDict._adopt_lowercased({"host": "example.test"}),
        query_string="",
        body=b"",
        path_params={},
        user=user,
    )


def test_view_mixins_keep_their_order() -> None:
    check(
        "the login mixin binds the permission mixin's dispatch",
        _GuardedView.__dict__.get("_login_required_base_dispatch")
        is PermissionRequiredMixin.__dict__["dispatch"],
    )
    check(
        "the permission mixin binds the view's own dispatch",
        _GuardedView.__dict__.get("_permission_required_base_dispatch")
        is _TracingView.__dict__["dispatch"],
    )

    TRACE.clear()
    allowed = SessionUser({"id": 7, "username": "alice", "permissions": ["edit_user"]})
    response = asyncio.run(_GuardedView().dispatch(_request(allowed)))
    check("an allowed request reaches the view", TRACE == ["view.dispatch"], f"{TRACE}")
    check("the view answered", response.status == 200, f"{response.status}")

    TRACE.clear()
    denied = SessionUser({"id": 8, "username": "bob"})
    response = asyncio.run(_GuardedView().dispatch(_request(denied)))
    check("a user without the permission is refused", response.status == 403)
    check("and never reached the view", TRACE == [], f"{TRACE}")

    TRACE.clear()
    response = asyncio.run(_GuardedView().dispatch(_request(AnonymousUser())))
    check("an unauthenticated request is redirected", response.status == 302)
    check("and never reached the guard below", TRACE == [], f"{TRACE}")


# ── The nested route's queryset ──────────────────────────────────────────────


class _NestedComment(TimestampMixin):
    class Meta:
        table = "mro_binding_nested_comment"

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(default=0)
    body: str = Field(default="")


class _NestedCommentSerializer(ModelSerializer):
    class Meta:
        model = _NestedComment
        fields = ("id", "post_id", "body")


class _NestedCommentViewSet(NestedViewSetMixin, ViewSet):
    model = _NestedComment
    serializer_class = _NestedCommentSerializer
    parent_lookup_field = "post_id"


def test_nested_viewset_narrows_the_base_queryset() -> None:
    check(
        "the nested mixin binds the viewset's own get_queryset",
        _NestedCommentViewSet.__dict__.get("_nested_base_get_queryset")
        is ViewSet.__dict__["get_queryset"],
    )
    view = _NestedCommentViewSet()
    view._parent_lookup = "post_id"
    view.kwargs = {"post_id": 42}
    compiled = view.get_queryset().to_sql()
    check(
        "the parent id reaches the WHERE clause",
        "post_id" in compiled.sql and 42 in compiled.params,
        f"{compiled.sql} {compiled.params}",
    )

    # No parent id in the URL is refused by name — never the unscoped queryset
    # (every parent's rows) and never a filter on None (no parent's rows).
    view.kwargs = {}
    refused: MissingPathParameterError | None = None
    try:
        view.get_queryset()
    except MissingPathParameterError as exc:
        refused = exc
    check(
        "no parent id in the URL is refused, naming the parameter",
        refused is not None and refused.name == "post_id",
        repr(refused),
    )


def main() -> bool:
    test_helper_binds_the_successor()
    test_public_id_mixin_reaches_the_composed_base()
    test_signed_session_mixin_reaches_the_composed_base()
    test_view_mixins_keep_their_order()
    test_nested_viewset_narrows_the_base_queryset()
    return finish()


if __name__ == "__main__":
    run_main(main)
