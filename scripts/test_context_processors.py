"""Template context processors: every page rendered for a request knows the request.

# hyper-test: unit

What was wrong
--------------
``app.render(template, context, status)`` took no request, so every service
that rendered pages built the same context by hand before each call — the
signed-in user, whether they are staff, the CSRF token read from a cookie whose
name was typed into the service (``request.cookies.get("csrftoken", "")``), the
pending flash messages. Eight services did it, one of them ten times inline,
and one read the staff flag as ``user_data.get("groups")`` with an
``isinstance(groups, list)`` guard rather than the user's own answer.

What the fix is
---------------
``app.context_processor(fn)`` registers a synchronous ``fn(request) -> dict``;
``app.render(template, ctx, request=request)`` (and ``shortcuts.render``)
merges every processor, in registration order, under the handler's ``ctx``.
The built-in :class:`~hyperdjango.context_processors.RequestContext` supplies
``user`` (the signed-in user, None for nobody — ``{% if user %}`` is how the
bundled templates ask, and an ``AnonymousUser`` is truthy), ``is_authenticated``,
``is_staff`` (the user's own answer, derived from RBAC groups on a
``SessionUser``), ``csrf_token`` (from the configured CSRF cookie) with
``csrf_field``, and the pending ``messages``. The processors live on the
application's serve record (not a new attribute of the application, which
would push another of its names past the shared-key cut), pinned when it
starts serving; registering after that is refused.

What this proves, by outcome
----------------------------
A render with a request carries the built-ins; one without carries none of
them. A staff session renders ``is_staff`` true from its groups, an anonymous
request (with or without an AnonymousUser) renders no user. The CSRF token is the configured cookie's.
Flash messages added to the session render and are not spent by the render.
Registered processors merge in order, the later over the earlier, and the
handler's context over all of them. The same processor registered twice runs
once; an async one is refused; one registered after the application started
serving is refused.

Measured peak RSS: 159 MB (run JSON ``peak_rss_mb``).
"""

import tempfile
from pathlib import Path

from hyperdjango.app import HyperApp
from hyperdjango.auth.sessions import _SessionDict
from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.messages import SUCCESS, add_message, get_messages
from hyperdjango.request import Request
from hyperdjango.shortcuts import render
from hyperdjango.testkit import check, finish, run_main

PAGE = (
    "user={{ user.username }}|auth={{ is_authenticated }}|staff={{ is_staff }}"
    "|csrf={{ csrf_token }}|field={{ csrf_field }}"
    "|msgs={% for m in messages %}{{ m.text }};{% endfor %}"
    "|a={{ a }}|b={{ b }}|c={{ c }}"
)


def _request(user: SessionUser | AnonymousUser | None, cookie: str = "") -> Request:
    headers = {"cookie": cookie} if cookie else {}
    request = Request(method="GET", path="/page", headers=headers)
    request.user = user
    return request


def _builtins(app: HyperApp) -> None:
    anon = app.template_context(_request(None))
    check("an unauthenticated render has no user", anon["user"] is None)
    anonymous = app.template_context(_request(AnonymousUser()))
    check(
        "nor does one carrying an AnonymousUser",
        anonymous["user"] is None and anonymous["is_authenticated"] is False,
    )
    check("and is not authenticated", anon["is_authenticated"] is False)
    check("and not staff", anon["is_staff"] is False)
    check("no session, no messages", anon["messages"] == [])

    staff = SessionUser({"id": 7, "username": "sam", "groups": ["staff"]})
    request = _request(staff, cookie="csrftoken=tok-123; other=x")
    ctx = app.template_context(request)
    check("the session user is the user", ctx["user"] is staff)
    check("is_staff comes from the groups", ctx["is_staff"] is True)
    check("the CSRF token is the configured cookie's", ctx["csrf_token"] == "tok-123")
    check("with the middleware's form field", ctx["csrf_field"] == "_csrf_token")

    reader = SessionUser({"id": 8, "username": "rae", "groups": ["reader"]})
    check(
        "a non-staff session is not staff",
        app.template_context(_request(reader))["is_staff"] is False,
    )

    request = _request(reader)
    request.session = _SessionDict({"id": 8})
    add_message(request, SUCCESS, "Saved")
    ctx = app.template_context(request)
    check(
        "a pending flash message renders",
        [m["text"] for m in ctx["messages"]] == ["Saved"],
    )
    check(
        "and the render does not spend it", len(get_messages(request, clear=False)) == 1
    )


def _ordering(app: HyperApp) -> None:
    calls: list[str] = []

    def first(request: Request) -> dict[str, str]:
        calls.append("first")
        return {"a": "first", "b": "first"}

    def second(request: Request) -> dict[str, str]:
        calls.append("second")
        return {"b": "second", "c": "second"}

    app.context_processor(first)
    app.context_processor(second)
    app.context_processor(first)
    ctx = app.template_context(_request(None), {"c": "handler"})
    check(
        "processors run once each, in order", calls == ["first", "second"], str(calls)
    )
    check("the later processor's value wins", ctx["b"] == "second")
    check("the handler's value wins over every processor", ctx["c"] == "handler")
    check("the earlier processor's other names stay", ctx["a"] == "first")

    async def refused(request: Request) -> dict[str, str]:
        return {}

    try:
        app.context_processor(refused)
        accepted = True
    except TypeError:
        accepted = False
    check("an async processor is refused", not accepted)


def _renders(tmp: Path) -> None:
    (tmp / "page.html").write_text(PAGE)
    (tmp / "bare.html").write_text(
        "user:{% if user is defined %}yes{% else %}no{% endif %}"
        "|a:{% if a is defined %}yes{% else %}no{% endif %}|b:{{ b }}"
    )
    app = HyperApp(title="ctx", templates=str(tmp))

    @app.context_processor
    def extra(request: Request) -> dict[str, str]:
        return {"a": "from-processor"}

    staff = SessionUser({"id": 9, "username": "sue", "groups": ["staff"]})
    request = _request(staff, cookie="csrftoken=abc")
    request.app = app
    body = app.render("page.html", {"b": "from-handler"}, request=request).body.decode()
    check(
        "render(request=) carries the built-ins",
        "user=sue|auth=True|staff=True|csrf=abc" in body,
        body,
    )
    check("and the registered processor", "a=from-processor" in body, body)
    check("and the handler's context", "b=from-handler" in body, body)
    bare = app.render("bare.html", {"b": "only"}).body.decode()
    check(
        "render() without a request carries no processor names",
        bare == "user:no|a:no|b:only",
        bare,
    )
    via_shortcut = render(request, "page.html", {"b": "short"}).body.decode()
    check(
        "shortcuts.render passes the request",
        "user=sue" in via_shortcut and "b=short" in via_shortcut,
        via_shortcut,
    )

    app._prepare_for_service()

    def late(request: Request) -> dict[str, str]:
        return {}

    try:
        app.context_processor(late)
        registered = True
    except RuntimeError:
        registered = False
    check("a processor registered after serving started is refused", not registered)
    after = app.render("page.html", {}, request=request).body.decode()
    check("the pinned processors still render", "a=from-processor" in after, after)


def main() -> bool:
    _builtins(HyperApp(title="ctx-builtins"))
    _ordering(HyperApp(title="ctx-order"))
    with tempfile.TemporaryDirectory(prefix="ctxproc_") as tmp:
        _renders(Path(tmp))
    return finish()


if __name__ == "__main__":
    run_main(main)
