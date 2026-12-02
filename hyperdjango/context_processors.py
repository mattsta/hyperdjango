"""Template context processors: what every page rendered for a request knows.

A page rendered for a request needs the same handful of values whichever
handler renders it — who is signed in, whether they are staff, the CSRF token a
form must echo, the flash messages waiting for them — and every service used to
build that dict by hand before each ``app.render`` call, with its own reading of
each value (``request.cookies.get("csrftoken", "")`` with the cookie name typed
in, ``user_data.get("groups")`` where ``user.in_group`` is the answer).

A context processor is a synchronous callable ``fn(request) -> dict`` that
contributes names to that context. ``app.render(template, ctx, request=request)``
merges every processor the application has, in registration order, under the
handler's own ``ctx`` (a handler's value wins). :func:`request_context` is the
built-in one every application starts with; ``@app.context_processor`` adds
more (an organization, a theme, a feature flag table).

Processors run on a render, so they read attributes and nothing else: no
query, no I/O. A value that needs the database belongs in the handler.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hyperdjango.conf import get_setting
from hyperdjango.messages import get_messages
from hyperdjango.request import Request
from hyperdjango.standalone_middleware import CSRF_FORM_FIELD

# The user types name what a template may receive; nothing here constructs or
# tests one — the processor reads the attributes every user type exposes. They
# are named for the type checker only, so importing the application (which
# registers this processor) does not import the authorization layer and
# register its tables. The ``type`` aliases below are evaluated lazily.
if TYPE_CHECKING:
    from hyperdjango.auth.user import SessionUser, User

type TemplateValue = (
    str
    | int
    | float
    | bool
    | None
    | User
    | SessionUser
    | list[dict[str, str | int]]
    | dict[str, str]
)
type TemplateContext = dict[str, TemplateValue]
#: What a route hands a template: the processors' TemplateContext and its own
#: names over them — model instances, lists of them, forms, flags. A template
#: reads attributes and items of whatever it is given by name (reflection), so
#: the values are honestly object; TemplateValue is the processors' narrower
#: contract.
type RenderContext = dict[str, object]
type ContextProcessor = Callable[[Request], TemplateContext]


@dataclass(frozen=True, slots=True)
class RequestContext:
    """The built-in processor: the signed-in user, staff flag, CSRF token and
    pending flash messages.

    ``user`` is the signed-in user the identity establisher put on the
    request (a ``SessionUser`` or a ``User``), and None when nobody is signed
    in — an ``AnonymousUser`` is truthy, and ``{% if user %}`` is how every
    bundled template asks whether someone is. ``is_authenticated`` says the
    same as a bool. ``is_staff`` is the user's own answer, which a
    ``SessionUser`` derives from its RBAC groups. ``csrf_token`` is the
    double-submit token ``CSRFMiddleware`` issued (it seeds the cookie on the
    request of a safe method, so a form's first render carries it), and
    ``csrf_field`` is the form field name the middleware reads it back from.
    ``messages`` are the pending flash messages, not spent: the
    ``MessageMiddleware`` spends exactly the ones a page response delivered.

    ``csrf_cookie`` is resolved once, when the processor is built, rather
    than read from settings on every render.
    """

    csrf_cookie: str
    csrf_field: str = CSRF_FORM_FIELD

    def __call__(self, request: Request) -> TemplateContext:
        user = request.user
        signed_in = user is not None and user.is_authenticated
        return {
            "user": user if signed_in else None,
            "is_authenticated": signed_in,
            "is_staff": signed_in and user.is_staff,
            "csrf_token": request.cookies.get(self.csrf_cookie, ""),
            "csrf_field": self.csrf_field,
            "messages": get_messages(request, clear=False)
            if request.session is not None
            else [],
        }


def request_context() -> RequestContext:
    """The built-in processor, bound to the configured CSRF cookie name."""
    return RequestContext(csrf_cookie=get_setting("CSRF_COOKIE_NAME"))
