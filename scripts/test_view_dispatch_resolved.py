#!/usr/bin/env python3
# hyper-test: unit
"""A guarded view's dispatch reads a table its class statement resolved.

Run: uv run hyper-test view_dispatch_resolved

What was wrong
--------------
``View.dispatch`` asked two questions on every request that have the same
answer every time: which function this HTTP method names on this class, and
whether it is a coroutine function. It asked them with ``getattr``, which
builds a bound method and takes a reference on the shared function it found,
and with ``inspect.iscoroutinefunction``, which reaches a module object and the
function bound on it. Both of those objects are shared by every thread in the
process, so on free-threaded 3.14 the two lookups do not parallelise.

A view registered WITHOUT a guard never reached them: its registration
pre-resolved the table and the dispatch body read the answer out of it. But
that body was chosen only for a class that inherits ``View.dispatch``
unchanged, and composing ``LoginRequiredMixin`` or ``PermissionRequiredMixin``
— or writing any ``dispatch`` override — makes the class override it. So every
guarded view in the platform permanently missed the pre-resolved path and ran
the two lookups per request. Measured: a plain class-based view dispatched at
the machine's control across twenty-four threads while the same view behind the
login mixin read a third of it, and removing the mixin's ``super()`` closure
cell moved that by five points and no further.

Storing the table on the class is not by itself the fix, because one
``dispatch`` body shared by every view class in the process reads it through an
attribute of a different class on every route and stops specialising. So each
view class compiles its own dispatch over its own table, into a pinned
namespace, and the guard mixins bind THAT as the implementation they hand the
request on to.

What this proves
----------------
* SHAPE: every shipped view class carries its resolved table and its compiled
  dispatch in its own class dictionary, and a class composing either guard
  mixin has that compiled dispatch bound into the mixin's base slot — so the
  guard hands the request to the table, not to the lookup.
* SHAPE: no function on a guarded view's request path — the trampoline, the
  general dispatch body, the mixin's dispatch, the compiled dispatch — names
  ``getattr``, ``inspect`` or ``iscoroutinefunction``; neither does
  ``View.dispatch``, which now delegates. The lookup dispatch still exists and
  still names them, and nothing on that path reaches it.
* SHAPE: after warm-up, every attribute and global load in a guarded view's
  compiled dispatch is a SPECIALISED instruction. An attribute read that falls
  back to the generic path takes the owner's critical section, which is the
  shape this whole package exists to remove.
* BEHAVIOUR: a method the class does not implement is a 405 carrying the Allow
  header, HEAD falls back to GET, an implemented OPTIONS is called and an
  unimplemented one is a 405, async and sync handlers are both called
  correctly, each guard short-circuits before the handler with its own status,
  a user's ``dispatch`` override is honoured and its ``super()`` call reaches
  the table, a subclass that adds a handler under an overriding ``dispatch``
  still dispatches it, and two guard mixins on one view run in MRO order.
* BEHAVIOUR: twenty-four threads dispatching through one guarded registration
  at once each get their own answer.

Reverting the fix fails this. Put the ``getattr``/``inspect`` body back in
``View.dispatch`` and the co-names checks fail by name; drop
``View.__init_subclass__`` and every table and binding check fails by name.

Measured peak RSS: 166 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import asyncio
import dis
import json
from concurrent.futures import ThreadPoolExecutor
from types import FunctionType

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.rest import GenericAPIView, ViewSet
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import (
    CreateView,
    DeleteView,
    DetailView,
    ListView,
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UpdateView,
    View,
    _dispatch_by_lookup,
)

#: How many threads dispatch at once in the independence check. The platform
#: serves on this many, so this is the width the shape has to hold at.
CONCURRENCY: int = 24

#: How many dispatches warm the compiled body before it is disassembled. The
#: interpreter specialises an instruction after a handful of consistent
#: executions; this is comfortably past that and still a fraction of a second.
WARM_UP: int = 300

#: The names a per-request dispatch must not reach. ``getattr`` builds a bound
#: method and takes a reference on the shared function it finds; ``inspect``
#: is a module object and ``iscoroutinefunction`` the function bound on it.
FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {"getattr", "inspect", "iscoroutinefunction"}
)

#: The shipped view classes. Each is a class statement in the platform, so each
#: must carry its own table and its own compiled dispatch.
SHIPPED: tuple[type, ...] = (
    View,
    ListView,
    DetailView,
    CreateView,
    UpdateView,
    DeleteView,
    ViewSet,
    GenericAPIView,
)


# ── the views under test ─────────────────────────────────────────────────────


class Plain(View):
    """A view with an async GET, a SYNC post, and an OPTIONS of its own."""

    async def get(self, request, **kwargs):
        return Response.json({"who": "get", "label": self.label})

    def post(self, request, **kwargs):
        return Response.json({"who": "post"}, status=201)

    async def options(self, request, **kwargs):
        return Response.json({"who": "options"})

    label: str = "plain"


class NoOptions(View):
    """A view that implements only GET, so OPTIONS has no handler."""

    async def get(self, request, **kwargs):
        return Response.json({"who": "get"})


class LoginGuarded(LoginRequiredMixin, Plain):
    """The shape this package exists for: a guard in front of the table."""


class PermGuarded(PermissionRequiredMixin, Plain):
    permission_required = "edit_user"


class DoubleGuarded(LoginRequiredMixin, PermissionRequiredMixin, Plain):
    """Both guards on one view: the MRO decides what each hands on to."""

    permission_required = "edit_user"


class Overrides(Plain):
    """A user's own ``dispatch``, calling the base through ``super()``."""

    async def dispatch(self, request, **kwargs):
        response = await super().dispatch(request, **kwargs)
        response.headers["X-Overridden"] = "yes"
        return response


class ExtendsOverride(Overrides):
    """A subclass that adds a handler under an inherited override."""

    async def put(self, request, **kwargs):
        return Response.json({"who": "put"})


class Speciality(LoginRequiredMixin, View):
    """The one class the table is measured on, alone, for the disassembly.

    Guarded, because that is the path the compiled dispatch is reached on: an
    unguarded registration answers out of the table in the registration body
    and never calls this at all.
    """

    async def get(self, request, **kwargs):
        return Response.json({"who": "speciality"})


#: A registration each, so the trampolines exist before anything is measured.
PLAIN_VIEW = Plain.as_view()
LOGIN_VIEW = LoginGuarded.as_view()
PERM_VIEW = PermGuarded.as_view()
DOUBLE_VIEW = DoubleGuarded.as_view()
OVERRIDES_VIEW = Overrides.as_view()
EXTENDS_VIEW = ExtendsOverride.as_view()
SPECIALITY_VIEW = Speciality.as_view()

ALICE = SessionUser({"id": 7, "username": "alice", "permissions": ["edit_user"]})
BOB = SessionUser({"id": 8, "username": "bob"})


def _request(method: str = "GET", path: str = "/probe", user=None) -> Request:
    return Request(
        method=method,
        path=path,
        headers=CaseInsensitiveDict._adopt_lowercased({"host": "example.test"}),
        query_string="",
        body=b"",
        path_params={},
        user=user,
    )


def _dispatch(view, request: Request) -> Response:
    return asyncio.run(view(request))


def _body(response: Response) -> dict[str, object]:
    raw = response.body
    return json.loads(raw.decode() if isinstance(raw, bytes) else raw)


def _generated(cls: type) -> FunctionType | None:
    """The dispatch ``cls`` compiled over its own table, out of its own dict."""
    return cls.__dict__.get("_view_generated_dispatch")


def _registered(view) -> FunctionType | None:
    """The dispatch a registration hands every request to."""
    return view.__globals__["_plan"].dispatch


def _compiled_base(fn: FunctionType | None) -> FunctionType | None:
    """What a compiled guard hands on to, out of its own pinned namespace."""
    return None if fn is None else fn.__globals__.get("_base")


def _names(fn) -> frozenset[str]:
    """Every global and attribute name the function's own code reaches."""
    return frozenset(fn.__code__.co_names)


# ── shape: the table and the binding ─────────────────────────────────────────


def test_every_shipped_view_class_carries_its_table() -> None:
    for cls in SHIPPED:
        check(
            f"{cls.__name__} resolved its method table at class creation",
            "_dispatch_resolved" in cls.__dict__,
            f"{sorted(cls.__dict__)[:6]}",
        )
        table = cls.__dict__.get("_dispatch_resolved")
        check(
            f"{cls.__name__}'s table is a mapping of method to handler and flag",
            isinstance(table, dict)
            and all(
                isinstance(name, str)
                and isinstance(entry, tuple)
                and len(entry) == 2
                and isinstance(entry[0], FunctionType)
                and isinstance(entry[1], bool)
                for name, entry in table.items()
            ),
            f"{table}",
        )
        check(
            f"{cls.__name__} compiled a dispatch over that table",
            isinstance(_generated(cls), FunctionType),
            f"{_generated(cls)}",
        )

    check(
        "the table names exactly the methods the class implements",
        set(Plain.__dict__["_dispatch_resolved"]) == {"get", "head", "post", "options"},
        f"{sorted(Plain.__dict__['_dispatch_resolved'])}",
    )
    check(
        "an async handler is recorded as one and a sync handler is not",
        Plain.__dict__["_dispatch_resolved"]["get"][1] is True
        and Plain.__dict__["_dispatch_resolved"]["post"][1] is False,
        f"{Plain.__dict__['_dispatch_resolved']}",
    )
    check(
        "a subclass gets its own table, not an ancestor's",
        ExtendsOverride.__dict__["_dispatch_resolved"]
        is not Overrides.__dict__["_dispatch_resolved"]
        and "put" in ExtendsOverride.__dict__["_dispatch_resolved"],
        f"{sorted(ExtendsOverride.__dict__['_dispatch_resolved'])}",
    )


def test_each_guard_hands_the_request_to_the_table() -> None:
    check(
        "the login guard's base slot is the view's own compiled dispatch",
        LoginGuarded.__dict__.get("_login_required_base_dispatch")
        is _generated(LoginGuarded),
        f"{LoginGuarded.__dict__.get('_login_required_base_dispatch')}",
    )
    check(
        "the permission guard's base slot is the view's own compiled dispatch",
        PermGuarded.__dict__.get("_permission_required_base_dispatch")
        is _generated(PermGuarded),
        f"{PermGuarded.__dict__.get('_permission_required_base_dispatch')}",
    )
    check(
        "neither guard is left pointing at the generic View.dispatch",
        LoginGuarded.__dict__.get("_login_required_base_dispatch")
        is not View.__dict__["dispatch"]
        and PermGuarded.__dict__.get("_permission_required_base_dispatch")
        is not View.__dict__["dispatch"],
    )
    check(
        "stacked, the outer guard still hands on to the inner one",
        DoubleGuarded.__dict__.get("_login_required_base_dispatch")
        is PermissionRequiredMixin.__dict__["dispatch"],
        f"{DoubleGuarded.__dict__.get('_login_required_base_dispatch')}",
    )
    check(
        "and the inner guard hands on to the view's compiled dispatch",
        DoubleGuarded.__dict__.get("_permission_required_base_dispatch")
        is _generated(DoubleGuarded),
        f"{DoubleGuarded.__dict__.get('_permission_required_base_dispatch')}",
    )
    # The slots above are what the mixins' own bodies read — a user override's
    # super() and a direct view.dispatch() call. A registration hands the
    # request to the guard each class compiled for itself, which chains
    # compiled to compiled and ends in the same table.
    for label, cls, view in (
        ("login", LoginGuarded, LOGIN_VIEW),
        ("permission", PermGuarded, PERM_VIEW),
        ("stacked", DoubleGuarded, DOUBLE_VIEW),
    ):
        entry = _registered(view)
        check(
            f"the {label} registration hands the request to its class's own guard",
            entry is not None and entry is cls.__dict__.get("_guard_entry_dispatch"),
            f"{entry}",
        )
    check(
        "a single guard's compiled body hands on to the view's compiled dispatch",
        _compiled_base(LoginGuarded.__dict__.get("_login_required_compiled_dispatch"))
        is _generated(LoginGuarded)
        and _compiled_base(
            PermGuarded.__dict__.get("_permission_required_compiled_dispatch")
        )
        is _generated(PermGuarded),
    )
    check(
        "stacked, the outer compiled guard hands on to the inner COMPILED guard",
        _compiled_base(DoubleGuarded.__dict__.get("_guard_entry_dispatch"))
        is DoubleGuarded.__dict__.get("_permission_required_compiled_dispatch"),
        f"{_compiled_base(DoubleGuarded.__dict__.get('_guard_entry_dispatch'))}",
    )
    check(
        "and the inner compiled guard hands on to the view's compiled dispatch",
        _compiled_base(
            DoubleGuarded.__dict__.get("_permission_required_compiled_dispatch")
        )
        is _generated(DoubleGuarded),
    )


def test_no_lookup_on_a_guarded_request_path() -> None:
    path: tuple[tuple[str, object], ...] = (
        ("the trampoline", LOGIN_VIEW),
        ("the general dispatch body", LOGIN_VIEW.__globals__["_dispatch"]),
        ("the login guard's dispatch", LoginRequiredMixin.__dict__["dispatch"]),
        (
            "the permission guard's dispatch",
            PermissionRequiredMixin.__dict__["dispatch"],
        ),
        ("the login registration's compiled guard", _registered(LOGIN_VIEW)),
        ("the stacked registration's compiled guard", _registered(DOUBLE_VIEW)),
        (
            "the stacked class's compiled permission guard",
            DoubleGuarded.__dict__.get("_permission_required_compiled_dispatch"),
        ),
        ("the view's compiled dispatch", _generated(LoginGuarded)),
        ("View.dispatch", View.__dict__["dispatch"]),
    )
    for label, fn in path:
        reached = _names(fn) & FORBIDDEN_NAMES
        check(
            f"{label} reaches no per-request lookup",
            not reached,
            f"reaches {sorted(reached)}",
        )
    check(
        "the lookup dispatch is still there for the shapes that need it",
        _names(_dispatch_by_lookup) & FORBIDDEN_NAMES
        == {"getattr", "inspect", "iscoroutinefunction"},
        f"{sorted(_names(_dispatch_by_lookup) & FORBIDDEN_NAMES)}",
    )
    check(
        "the compiled dispatch reads its table as a global, not off the view",
        "_resolved" in _generated(LoginGuarded).__code__.co_names
        and not _generated(LoginGuarded).__code__.co_freevars,
        f"{_generated(LoginGuarded).__code__.co_names}",
    )


def test_every_load_in_the_compiled_dispatch_specialises() -> None:
    """Warm one class's compiled dispatch, then read its disassembly.

    A separate class from every other check, because the interpreter
    specialises a load against the shapes it has actually seen there — a body
    warmed by two different view classes would say less than one warmed by the
    one class it belongs to, which is how a registered route uses it.
    """
    for _ in range(WARM_UP):
        _dispatch(SPECIALITY_VIEW, _request(user=ALICE))
    for _ in range(WARM_UP):
        _dispatch(SPECIALITY_VIEW, _request(method="DELETE", user=ALICE))

    generic: list[str] = []
    for instruction in dis.get_instructions(_generated(Speciality), adaptive=True):
        if instruction.opname in {"LOAD_ATTR", "LOAD_GLOBAL"}:
            generic.append(f"{instruction.opname} {instruction.argrepr}")
    check(
        "every attribute and global load specialised after warm-up",
        not generic,
        f"still generic: {generic}",
    )


# ── behaviour ────────────────────────────────────────────────────────────────


def test_both_kinds_of_handler_are_called() -> None:
    response = _dispatch(PLAIN_VIEW, _request())
    check("an async GET answers", _body(response) == {"who": "get", "label": "plain"})
    created = _dispatch(PLAIN_VIEW, _request("POST"))
    check(
        "a sync POST is called without being awaited",
        created.status == 201 and _body(created) == {"who": "post"},
        f"{created.status} {_body(created)}",
    )


def test_a_method_without_a_handler_is_a_405() -> None:
    refused = _dispatch(PLAIN_VIEW, _request("PUT"))
    check("an unimplemented method is refused", refused.status == 405)
    check(
        "and the refusal lists the methods that are implemented",
        refused.headers.get("Allow") == "GET, HEAD, POST, OPTIONS",
        f"{refused.headers.get('Allow')}",
    )
    unknown = _dispatch(PLAIN_VIEW, _request("BREW"))
    check(
        "a method the class never lists is refused too",
        unknown.status == 405,
        f"{unknown.status}",
    )


def test_head_falls_back_to_get() -> None:
    response = _dispatch(PLAIN_VIEW, _request("HEAD"))
    check(
        "HEAD reaches the GET handler",
        response.status == 200 and _body(response)["who"] == "get",
        f"{response.status} {_body(response)}",
    )


def test_options_is_the_class_s_own_or_a_405() -> None:
    answered = _dispatch(PLAIN_VIEW, _request("OPTIONS"))
    check(
        "a class that implements OPTIONS has it called",
        _body(answered) == {"who": "options"},
        f"{_body(answered)}",
    )
    refused = _dispatch(NoOptions.as_view(), _request("OPTIONS"))
    check(
        "a class that does not is refused",
        refused.status == 405,
        f"{refused.status}",
    )


def test_a_guard_short_circuits_before_the_handler() -> None:
    allowed = _dispatch(LOGIN_VIEW, _request(user=ALICE))
    check(
        "an authenticated request reaches the handler",
        _body(allowed)["who"] == "get",
        f"{_body(allowed)}",
    )
    redirected = _dispatch(LOGIN_VIEW, _request(user=AnonymousUser()))
    check(
        "an unauthenticated one is redirected, not dispatched",
        redirected.status == 302,
        f"{redirected.status}",
    )
    anonymous = _dispatch(PERM_VIEW, _request(user=None))
    check("no user at all is a 401", anonymous.status == 401, f"{anonymous.status}")
    denied = _dispatch(PERM_VIEW, _request(user=BOB))
    check(
        "a user without the permission is a 403",
        denied.status == 403,
        f"{denied.status}",
    )
    permitted = _dispatch(PERM_VIEW, _request(user=ALICE))
    check(
        "a user with it reaches the handler",
        _body(permitted)["who"] == "get",
        f"{_body(permitted)}",
    )


def test_stacked_guards_keep_their_mro_order() -> None:
    both = _dispatch(DOUBLE_VIEW, _request(user=ALICE))
    check(
        "a request that clears both guards reaches the handler",
        _body(both)["who"] == "get",
        f"{_body(both)}",
    )
    check(
        "the outer guard refuses first, before the inner one is consulted",
        _dispatch(DOUBLE_VIEW, _request(user=AnonymousUser())).status == 302,
    )
    check(
        "and the inner guard refuses on its own terms",
        _dispatch(DOUBLE_VIEW, _request(user=BOB)).status == 403,
    )
    posted = _dispatch(DOUBLE_VIEW, _request("POST", user=ALICE))
    check(
        "a sync handler behind two guards is still called correctly",
        posted.status == 201,
        f"{posted.status}",
    )
    refused = _dispatch(DOUBLE_VIEW, _request("PUT", user=ALICE))
    check(
        "and a method with no handler is still a 405 behind them",
        refused.status == 405,
        f"{refused.status}",
    )


def test_a_user_dispatch_override_is_honoured() -> None:
    response = _dispatch(OVERRIDES_VIEW, _request())
    check(
        "the override ran",
        response.headers.get("X-Overridden") == "yes",
        f"{response.headers.get('X-Overridden')}",
    )
    check(
        "and its super() call reached the handler through the table",
        _body(response)["who"] == "get",
        f"{_body(response)}",
    )
    added = _dispatch(EXTENDS_VIEW, _request("PUT"))
    check(
        "a handler added under an inherited override is dispatched",
        _body(added) == {"who": "put"},
        f"{added.status} {_body(added)}",
    )
    check(
        "and the inherited override still ran for it",
        added.headers.get("X-Overridden") == "yes",
        f"{added.headers.get('X-Overridden')}",
    )


def test_concurrent_guarded_dispatch_is_independent() -> None:
    def one(index: int) -> tuple[int, str]:
        user = SessionUser({"id": index, "username": f"u{index}"})
        body = _body(_dispatch(LOGIN_VIEW, _request(path=f"/p/{index}", user=user)))
        refused = _dispatch(LOGIN_VIEW, _request("PUT", user=user)).status
        return index, f"{body['who']}:{refused}"

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = dict(pool.map(one, range(CONCURRENCY)))
    check(
        f"{CONCURRENCY} threads each got their own answer",
        len(results) == CONCURRENCY
        and all(value == "get:405" for value in results.values()),
        str(sorted(set(results.values()))),
    )


def main() -> bool:
    print("=" * 70)
    print("view dispatch resolved at class creation")
    print("=" * 70)
    test_every_shipped_view_class_carries_its_table()
    test_each_guard_hands_the_request_to_the_table()
    test_no_lookup_on_a_guarded_request_path()
    test_every_load_in_the_compiled_dispatch_specialises()
    test_both_kinds_of_handler_are_called()
    test_a_method_without_a_handler_is_a_405()
    test_head_falls_back_to_get()
    test_options_is_the_class_s_own_or_a_405()
    test_a_guard_short_circuits_before_the_handler()
    test_stacked_guards_keep_their_mro_order()
    test_a_user_dispatch_override_is_honoured()
    test_concurrent_guarded_dispatch_is_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
