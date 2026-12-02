#!/usr/bin/env python3
# hyper-test: unit
"""A guard still runs when a registration hands a view its handler.

Run: uv run hyper-test view_shadowed_handler_guard

What was wrong
--------------
``View.as_view(get=fn)`` stores ``fn`` on each view instance, unbound, where a
per-request lookup finds it ahead of the class's own ``get``. That one shape
is dispatched by looking the handler up per request — and ``as_view`` handed
such a registration straight to the lookup whatever the class ran first. On a
``LoginRequiredMixin`` view the login check never ran: an anonymous request
reached the handler and got a 200. The same went for ``PermissionRequiredMixin``
and for a user's own ``dispatch`` override.

What the fix is
---------------
A class that runs something before its handler table — a guard or a
``dispatch`` override — is registered through a subclass built at
registration whose table dispatch IS the lookup. The guard chain compiles and
runs exactly as it does for the class; it now ends in the lookup that finds
the shadowed handler. A plain view with a shadowed handler keeps the direct
lookup.

What this proves
----------------
* An anonymous request to a login-guarded view registered with ``get=fn`` is
  redirected, not served; an authenticated one reaches ``fn``, not the class's
  ``get``.
* A permission-guarded view registered with ``get=fn`` refuses a user without
  the permission (403) and serves ``fn`` to one who has it; a
  ``permission_required`` initkwarg alongside ``get=fn`` is honoured.
* Two stacked guards both run before the shadowed handler.
* A user ``dispatch`` override runs before the shadowed handler.
* A plain view with a shadowed handler still serves ``fn``; the published
  ``view_class`` is still the registered class.

With only the fix reverted the anonymous and unpermitted requests are served
(200) and these checks name them.

Measured peak RSS: 70 MB.
"""

import asyncio
import json

from hyperdjango.auth.user import SessionUser
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.response import Response
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.views import LoginRequiredMixin, PermissionRequiredMixin, View

ALICE = SessionUser({"id": 7, "username": "alice", "permissions": ["edit_user"]})
BOB = SessionUser({"id": 8, "username": "bob"})


def _request(user=None) -> Request:
    return Request(
        method="GET",
        path="/probe",
        headers=CaseInsensitiveDict._adopt_lowercased({"host": "example.test"}),
        query_string="",
        body=b"",
        path_params={},
        user=user,
    )


def _dispatch(view, user=None) -> Response:
    return asyncio.run(view(_request(user)))


def _who(response: Response) -> str:
    raw = response.body
    return json.loads(raw.decode() if isinstance(raw, bytes) else raw)["who"]


async def shadow_get(request, **kwargs):
    return Response.json({"who": "initkwarg-get"})


class LoginView(LoginRequiredMixin, View):
    async def get(self, request, **kwargs):
        return Response.json({"who": "class-get"})


class PermView(PermissionRequiredMixin, View):
    permission_required = "edit_user"

    async def get(self, request, **kwargs):
        return Response.json({"who": "class-get"})


class BothView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "edit_user"

    async def get(self, request, **kwargs):
        return Response.json({"who": "class-get"})


class OverrideView(View):
    async def dispatch(self, request, **kwargs):
        if request.user is None:
            return Response.error(418, "override ran")
        return await super().dispatch(request, **kwargs)

    async def get(self, request, **kwargs):
        return Response.json({"who": "class-get"})


class PlainView(View):
    async def get(self, request, **kwargs):
        return Response.json({"who": "class-get"})


def check_login_guard() -> None:
    view = LoginView.as_view(get=shadow_get)
    anonymous = _dispatch(view)
    check(
        "login guard: anonymous is redirected, not served",
        anonymous.status == 302,
        f"status={anonymous.status}",
    )
    served = _dispatch(view, ALICE)
    check(
        "login guard: authenticated reaches the shadowed handler",
        served.status == 200 and _who(served) == "initkwarg-get",
    )
    check(
        "the published view_class is the registered class", view.view_class is LoginView
    )


def check_permission_guard() -> None:
    view = PermView.as_view(get=shadow_get)
    anonymous = _dispatch(view)
    check(
        "permission guard: anonymous is refused",
        anonymous.status == 401,
        f"status={anonymous.status}",
    )
    refused = _dispatch(view, BOB)
    check(
        "permission guard: a user without it gets 403",
        refused.status == 403,
        f"status={refused.status}",
    )
    served = _dispatch(view, ALICE)
    check(
        "permission guard: a permitted user reaches the shadowed handler",
        served.status == 200 and _who(served) == "initkwarg-get",
    )
    stricter = PermView.as_view(get=shadow_get, permission_required="delete_user")
    denied = _dispatch(stricter, ALICE)
    check(
        "a permission_required initkwarg beside get= is honoured",
        denied.status == 403,
        f"status={denied.status}",
    )


def check_stacked_guards() -> None:
    view = BothView.as_view(get=shadow_get)
    check("stacked: anonymous is redirected", _dispatch(view).status == 302)
    check(
        "stacked: authenticated without permission gets 403",
        _dispatch(view, BOB).status == 403,
    )
    served = _dispatch(view, ALICE)
    check(
        "stacked: permitted reaches the shadowed handler",
        served.status == 200 and _who(served) == "initkwarg-get",
    )


def check_override_and_plain() -> None:
    view = OverrideView.as_view(get=shadow_get)
    check(
        "a dispatch override runs before the shadowed handler",
        _dispatch(view).status == 418,
    )
    served = _dispatch(view, ALICE)
    check(
        "the override hands on to the shadowed handler",
        served.status == 200 and _who(served) == "initkwarg-get",
    )
    plain = PlainView.as_view(get=shadow_get)
    served = _dispatch(plain)
    check(
        "a plain view still serves the shadowed handler",
        served.status == 200 and _who(served) == "initkwarg-get",
    )
    unshadowed = LoginView.as_view()
    check(
        "an unshadowed guarded registration is unchanged",
        _dispatch(unshadowed).status == 302
        and _who(_dispatch(unshadowed, ALICE)) == "class-get",
    )


def main() -> bool:
    check_login_guard()
    check_permission_guard()
    check_stacked_guards()
    check_override_and_plain()
    return finish()


if __name__ == "__main__":
    run_main(main)
