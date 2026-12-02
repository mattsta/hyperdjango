# hyper-test: unit
"""Every guarded view class runs a guard compiled for itself.

What was wrong: ``LoginRequiredMixin.dispatch`` and
``PermissionRequiredMixin.dispatch`` were each ONE function shared by every
view class the mixin was composed into, and each reached what follows it on
the view's MRO through ``type(self)._login_required_base_dispatch`` /
``type(self)._permission_required_base_dispatch``. That is one attribute load
in one code object, reading a different class on every route. The interpreter
specialises it against the class it last saw and deoptimises on the next, and
a serving thread walking a mixed route table sees a different class on almost
every request, so the load ran the generic path — which on a free-threaded
build locks the class it reads. Five guarded views dispatched in turn measured
about half of this machine's control at twenty-four threads while one guarded
view alone measured the control: the one-class row could not see it.

What the fix is: each guarded class compiles each guard for itself when its
class statement runs, over a small pinned namespace holding what follows the
guard on THAT class's MRO and, for the permission guard, the class's
``permission_required`` as a tuple. Stacked guards chain compiled to compiled.
The registration hands the request to the outermost compiled guard; the
mixins' own bodies remain for a user's ``dispatch`` override reaching them
through ``super()`` and for a direct ``view.dispatch(request)`` call.

What this proves:

* SHAPE: each of five guarded classes (two login, two permission, one with
  both) is registered onto a guard of its own — not the mixins' shared body —
  that reads nothing off ``type(self)``; the stacked class's login guard hands
  on to its OWN compiled permission guard, which hands on to its own table.
* SHAPE: after the five are warmed in turn, the way one serving thread sees
  them, every attribute and global load in each class's compiled guard has
  specialised. On the tree before the fix the registrations call the shared
  bodies and these checks fail by name.
* BEHAVIOUR: an anonymous user is redirected to the login URL as before (the
  class's ``login_url``, an initkwarg's, or the setting), a user without the
  permission gets 403, no user on a permission-only view gets 401, a permitted
  user reaches the handler; two guards run in MRO order and the outer one
  short-circuits before the inner is consulted; a ``permission_required``
  initkwarg is still honoured; a user ``dispatch`` override composes with the
  guard; a subclass reaches its own handlers, not its parent's.
* BEHAVIOUR: twenty-four threads dispatching through the five classes each
  get their own answers.

Reverting the fix fails this: the registrations go back to the shared mixin
bodies, and every "own guard" and "reads nothing off the class" check fails.

Measured peak RSS: 180 MB. One interpreter, twenty-four threads for one check,
no database and no server.
"""

import asyncio
import dis
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from types import FunctionType

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.conf import get_setting
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import LoginRequiredMixin, PermissionRequiredMixin, View

#: How many threads dispatch at once in the independence check. The platform
#: serves on this many, so this is the width the shape has to hold at.
CONCURRENCY: int = 24

#: Rounds of the five-class walk before the disassembly is read. The
#: interpreter specialises after a handful of consistent executions; this is
#: comfortably past that and still a fraction of a second.
WARM_UP: int = 300

#: The names a compiled guard must not reach: the view's class, and the slots
#: the shared mixin bodies read off it.
FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "type",
        "_login_required_base_dispatch",
        "_permission_required_base_dispatch",
        "permission_required",
    }
)


# ── the five guarded classes ─────────────────────────────────────────────────


class LoginA(LoginRequiredMixin, View):
    async def get(self, request, **kwargs):
        return Response.json({"who": "login-a"})


class LoginB(LoginRequiredMixin, View):
    login_url = "/sign-in/"

    async def get(self, request, **kwargs):
        return Response.json({"who": "login-b"})


class PermA(PermissionRequiredMixin, View):
    permission_required = "edit_user"

    async def get(self, request, **kwargs):
        return Response.json({"who": "perm-a"})


class PermB(PermissionRequiredMixin, View):
    permission_required = ["edit_user", "view_user"]

    def get(self, request, **kwargs):
        return Response.json({"who": "perm-b"})


class Both(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "edit_user"

    async def get(self, request, **kwargs):
        return Response.json({"who": "both"})


FIVE: tuple[type, ...] = (LoginA, PermA, LoginB, Both, PermB)
#: What each class's handler answers.
WHO: dict[type, str] = {
    LoginA: "login-a",
    PermA: "perm-a",
    LoginB: "login-b",
    Both: "both",
    PermB: "perm-b",
}
REGISTRATIONS = tuple(cls.as_view() for cls in FIVE)


# ── the composition cases ────────────────────────────────────────────────────


class Overridden(LoginRequiredMixin, View):
    """A user's own ``dispatch``, reaching the guard through ``super()``."""

    async def dispatch(self, request, **kwargs):
        response = await super().dispatch(request, **kwargs)
        response.headers["X-Overridden"] = "yes"
        return response

    async def get(self, request, **kwargs):
        return Response.json({"who": "overridden"})


class SubOfLogin(LoginA):
    """A subclass that adds a handler: its guard must end in ITS table."""

    async def post(self, request, **kwargs):
        return Response.json({"who": "sub-post"}, status=201)


class SubOverride(LoginA):
    """A subclass overriding ``dispatch`` under an inherited compiled guard."""

    async def dispatch(self, request, **kwargs):
        response = await super().dispatch(request, **kwargs)
        response.headers["X-Sub"] = "yes"
        return response

    async def put(self, request, **kwargs):
        return Response.json({"who": "sub-put"})


OVERRIDDEN_VIEW = Overridden.as_view()
SUB_VIEW = SubOfLogin.as_view()
SUB_OVERRIDE_VIEW = SubOverride.as_view()
PERM_A_RECONFIGURED = PermA.as_view(permission_required="delete_user")
LOGIN_A_ELSEWHERE = LoginA.as_view(login_url="/elsewhere/")


@dataclass(slots=True)
class RecordingUser:
    """A user that records every permission it is asked about."""

    is_authenticated: bool
    asked: list[str] = field(default_factory=list)

    def has_perm(self, perm: str) -> bool:
        self.asked.append(perm)
        return False


ALICE = SessionUser(
    {"id": 7, "username": "alice", "permissions": ["edit_user", "view_user"]}
)
BOB = SessionUser({"id": 8, "username": "bob"})


def _request(method: str = "GET", user=None) -> Request:
    return Request(
        method=method,
        path="/probe",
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


def _plan_dispatch(view) -> FunctionType:
    """The dispatch a registration hands every request to."""
    return view.__globals__["_plan"].dispatch


def _loads(fn: FunctionType) -> list[str]:
    return [
        f"{instruction.opname} {instruction.argrepr}"
        for instruction in dis.get_instructions(fn, adaptive=True)
        if instruction.opname.startswith(("LOAD_ATTR", "LOAD_GLOBAL"))
    ]


def _generic_loads(fn: FunctionType) -> list[str]:
    return [
        load
        for load in _loads(fn)
        if load.split(" ")[0] in {"LOAD_ATTR", "LOAD_GLOBAL"}
    ]


def _guards_of(view) -> list[FunctionType]:
    """The registration's guard and every compiled guard it chains to.

    The first entry is whatever the registration calls, compiled or not, so a
    registration still pointing at a mixin's shared body is disassembled too.
    """
    fn = _plan_dispatch(view)
    chain: list[FunctionType] = [fn]
    while "_base" in fn.__globals__:
        fn = fn.__globals__["_base"]
        if "_base" not in fn.__globals__:
            break
        chain.append(fn)
    return chain


def _perms_of(cls: type) -> tuple[str, ...] | None:
    """The permissions ``cls``'s compiled permission guard checks, if it has one."""
    compiled = cls.__dict__.get("_permission_required_compiled_dispatch")
    return None if compiled is None else compiled.__globals__.get("_perms")


# ── shape ────────────────────────────────────────────────────────────────────


def test_each_class_is_registered_onto_its_own_guard() -> None:
    shared = {
        LoginRequiredMixin.__dict__["dispatch"],
        PermissionRequiredMixin.__dict__["dispatch"],
    }
    seen: set[FunctionType] = set()
    for cls, view in zip(FIVE, REGISTRATIONS, strict=True):
        entry = _plan_dispatch(view)
        check(
            f"{cls.__name__} is registered onto the guard it compiled for itself",
            entry is cls.__dict__.get("_guard_entry_dispatch") and entry is not None,
            f"{entry!r}",
        )
        check(
            f"{cls.__name__}'s guard is not a mixin's shared body",
            entry not in shared,
            f"{entry!r}",
        )
        reached = set(entry.__code__.co_names) & FORBIDDEN_NAMES
        check(
            f"{cls.__name__}'s guard reads nothing off the view's class",
            not reached,
            f"reaches {sorted(reached)}",
        )
        seen.add(entry)
    check("five classes, five distinct guards", len(seen) == len(FIVE), f"{len(seen)}")

    chain = _guards_of(REGISTRATIONS[FIVE.index(Both)])
    check(
        "the stacked class's login guard hands on to its own compiled permission guard",
        len(chain) == 2
        and chain[1] is Both.__dict__.get("_permission_required_compiled_dispatch"),
        f"{chain}",
    )
    check(
        "which hands on to the stacked class's own method table",
        len(chain) == 2
        and chain[1].__globals__.get("_base")
        is Both.__dict__["_view_generated_dispatch"],
        f"{chain[-1].__globals__.get('_base') if chain else None}",
    )
    check(
        "each single guard hands on to its class's own method table",
        all(
            _plan_dispatch(view).__globals__.get("_base")
            is cls.__dict__["_view_generated_dispatch"]
            for cls, view in zip(FIVE, REGISTRATIONS, strict=True)
            if cls is not Both
        ),
    )
    check(
        "a permission guard holds its class's permissions as a tuple",
        _perms_of(PermB) == ("edit_user", "view_user"),
    )


def test_every_load_in_every_guard_specialises() -> None:
    """Warm the five in turn, as one serving thread sees them, then read them.

    Every path through each guard is run — the pass, and each refusal — with
    one user type per site, so what is left generic is what the interpreter
    could not specialise, not what it never saw.
    """
    chains = [
        (cls, view, _guards_of(view))
        for cls, view in zip(FIVE, REGISTRATIONS, strict=True)
    ]
    for _ in range(WARM_UP):
        for cls, view, chain in chains:
            for user in (None, BOB, ALICE):
                _dispatch(view, _request(user=user))
                # An inner guard's own refusals are unreachable through the
                # outer one — the outer refuses first — so each guard in the
                # chain is also driven directly.
                for guard in chain[1:]:
                    asyncio.run(guard(cls(), _request(user=user)))
    for cls, view in zip(FIVE, REGISTRATIONS, strict=True):
        for guard in _guards_of(view):
            generic = _generic_loads(guard)
            check(
                f"{cls.__name__}: every load in {guard.__qualname__} specialised",
                not generic and bool(_loads(guard)),
                f"still generic: {generic}",
            )


# ── behaviour ────────────────────────────────────────────────────────────────


def test_anonymous_is_refused_as_before() -> None:
    login_url = get_setting("LOGIN_URL")
    for user in (None, AnonymousUser()):
        refused = _dispatch(REGISTRATIONS[0], _request(user=user))
        check(
            f"login guard redirects {type(user).__name__} to LOGIN_URL",
            refused.status == 302 and refused.headers.get("location") == login_url,
            f"{refused.status} {refused.headers}",
        )
    refused = _dispatch(REGISTRATIONS[FIVE.index(LoginB)], _request(user=None))
    check(
        "the class's own login_url is honoured",
        refused.status == 302 and refused.headers.get("location") == "/sign-in/",
        f"{refused.status} {refused.headers}",
    )
    refused = _dispatch(LOGIN_A_ELSEWHERE, _request(user=None))
    check(
        "a login_url initkwarg is honoured",
        refused.status == 302 and refused.headers.get("location") == "/elsewhere/",
        f"{refused.status} {refused.headers}",
    )
    refused = _dispatch(REGISTRATIONS[FIVE.index(PermA)], _request(user=None))
    check("no user on a permission view is 401", refused.status == 401)
    refused = _dispatch(
        REGISTRATIONS[FIVE.index(PermA)], _request(user=AnonymousUser())
    )
    check("an anonymous user on a permission view is 403", refused.status == 403)


def test_missing_permission_is_403_and_permitted_reaches_the_handler() -> None:
    for cls in (PermA, PermB, Both):
        view = REGISTRATIONS[FIVE.index(cls)]
        check(
            f"{cls.__name__}: missing permission is 403",
            _dispatch(view, _request(user=BOB)).status == 403,
        )
    partial = SessionUser({"id": 9, "username": "carol", "permissions": ["edit_user"]})
    check(
        "every listed permission is required, not just the first",
        _dispatch(REGISTRATIONS[FIVE.index(PermB)], _request(user=partial)).status
        == 403,
    )
    for cls, view in zip(FIVE, REGISTRATIONS, strict=True):
        response = _dispatch(view, _request(user=ALICE))
        check(
            f"{cls.__name__}: a permitted user reaches the handler",
            response.status == 200 and _body(response)["who"] == WHO[cls],
            f"{response.status} {response.body!r}",
        )
    check(
        "a method the class does not implement is still 405 behind the guard",
        _dispatch(REGISTRATIONS[0], _request("DELETE", user=ALICE)).status == 405,
    )


def test_stacked_guards_run_in_mro_order() -> None:
    view = REGISTRATIONS[FIVE.index(Both)]
    stranger = RecordingUser(is_authenticated=False)
    refused = _dispatch(view, _request(user=stranger))
    check(
        "the outer login guard refuses first",
        refused.status == 302,
        f"{refused.status}",
    )
    check(
        "and the inner permission guard is never consulted",
        stranger.asked == [],
        f"{stranger.asked}",
    )
    member = RecordingUser(is_authenticated=True)
    refused = _dispatch(view, _request(user=member))
    check(
        "an authenticated user reaches the inner guard, which refuses",
        refused.status == 403 and member.asked == ["edit_user"],
        f"{refused.status} {member.asked}",
    )


def test_a_permission_initkwarg_is_honoured() -> None:
    check(
        "the reconfigured registration does not use the class's compiled guard",
        _plan_dispatch(PERM_A_RECONFIGURED)
        is not PermA.__dict__.get("_guard_entry_dispatch"),
    )
    check(
        "a user with only the class's permission is refused the initkwarg's",
        _dispatch(PERM_A_RECONFIGURED, _request(user=ALICE)).status == 403,
    )
    allowed = SessionUser(
        {"id": 10, "username": "dave", "permissions": ["delete_user"]}
    )
    check(
        "and a user holding the initkwarg's permission reaches the handler",
        _dispatch(PERM_A_RECONFIGURED, _request(user=allowed)).status == 200,
    )


def test_a_user_dispatch_override_composes() -> None:
    refused = _dispatch(OVERRIDDEN_VIEW, _request(user=None))
    check(
        "an override's super() still reaches the guard, which refuses",
        refused.status == 302 and refused.headers.get("X-Overridden") == "yes",
        f"{refused.status} {refused.headers}",
    )
    allowed = _dispatch(OVERRIDDEN_VIEW, _request(user=ALICE))
    check(
        "and a permitted user goes through the override to the handler",
        allowed.status == 200
        and _body(allowed)["who"] == "overridden"
        and allowed.headers.get("X-Overridden") == "yes",
        f"{allowed.status} {allowed.headers}",
    )
    check(
        "a class with its own override records no compiled entry",
        Overridden.__dict__.get("_guard_entry_dispatch") is None,
    )


def test_a_subclass_reaches_its_own_handlers() -> None:
    check(
        "a subclass compiles its own guard rather than inheriting its parent's",
        SubOfLogin.__dict__.get("_guard_entry_dispatch") is not None
        and SubOfLogin.__dict__["_guard_entry_dispatch"]
        is not LoginA.__dict__.get("_guard_entry_dispatch"),
    )
    added = _dispatch(SUB_VIEW, _request("POST", user=ALICE))
    check(
        "the subclass's own handler is reached through its guard",
        added.status == 201 and _body(added)["who"] == "sub-post",
        f"{added.status}",
    )
    check(
        "and the guard still refuses on the subclass",
        _dispatch(SUB_VIEW, _request("POST", user=None)).status == 302,
    )
    put = _dispatch(SUB_OVERRIDE_VIEW, _request("PUT", user=ALICE))
    check(
        "an override on a subclass of a guarded class reaches the subclass's table",
        put.status == 200
        and _body(put)["who"] == "sub-put"
        and put.headers.get("X-Sub") == "yes",
        f"{put.status} {put.headers}",
    )
    check(
        "and the inherited guard still runs under that override",
        _dispatch(SUB_OVERRIDE_VIEW, _request("PUT", user=None)).status == 302,
    )


def test_concurrent_dispatch_through_five_classes_is_independent() -> None:
    expected = tuple(WHO[cls] for cls in FIVE)

    def one(index: int) -> tuple[int, str]:
        user = SessionUser(
            {
                "id": index,
                "username": f"u{index}",
                "permissions": ["edit_user", "view_user"] if index % 2 else [],
            }
        )
        answers: list[str] = []
        for _ in range(50):
            for view, who in zip(REGISTRATIONS, expected, strict=True):
                response = _dispatch(view, _request(user=user))
                answers.append(
                    str(_body(response)["who"])
                    if response.status == 200
                    else f"{who}:{response.status}"
                )
        return index, "|".join(sorted(set(answers)))

    with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        results = dict(pool.map(one, range(CONCURRENCY)))
    permitted = "|".join(sorted(expected))
    refused = "|".join(
        sorted({"login-a", "login-b", "perm-a:403", "both:403", "perm-b:403"})
    )
    check(
        f"{CONCURRENCY} threads each got their own answers",
        len(results) == CONCURRENCY
        and all(
            value == (permitted if index % 2 else refused)
            for index, value in results.items()
        ),
        str(sorted(set(results.values()))),
    )


def main() -> bool:
    print("=" * 70)
    print("each guarded view class runs a guard compiled for itself")
    print("=" * 70)
    test_each_class_is_registered_onto_its_own_guard()
    test_every_load_in_every_guard_specialises()
    test_anonymous_is_refused_as_before()
    test_missing_permission_is_403_and_permitted_reaches_the_handler()
    test_stacked_guards_run_in_mro_order()
    test_a_permission_initkwarg_is_honoured()
    test_a_user_dispatch_override_composes()
    test_a_subclass_reaches_its_own_handlers()
    test_concurrent_dispatch_through_five_classes_is_independent()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
