"""
Flash messages — server-side messages that survive a single redirect.

Stored in the session, displayed once, then cleared.

Usage:
    from hyperdjango.messages import add_message, get_messages, success, error, info, warning

    # In a view handler:
    async def create_product(request):
        ...
        success(request, "Product created successfully")
        return Response.redirect("/products/")

    # In the next view (after redirect):
    async def list_products(request):
        messages = get_messages(request)  # [{"level": "success", "text": "Product created successfully"}]
        # Messages are automatically cleared after retrieval

    # Convenience functions:
    success(request, "Done!")
    error(request, "Something went wrong")
    info(request, "FYI: ...")
    warning(request, "Watch out!")
"""

from typing import Any, ClassVar

from hyperdjango.conf import get_setting
from hyperdjango.flash import FLASH_KEY, FLASH_MAX_PENDING, FlashSession
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder
from hyperdjango.native._crypto import token_hex

# Message levels (numeric for threshold filtering)
DEBUG = 10
INFO = 20
SUCCESS = 25
WARNING = 30
ERROR = 40

# String tags for each level (used in templates)
LEVEL_TAGS: frozendict[int, str] = frozendict(
    {
        DEBUG: "debug",
        INFO: "info",
        SUCCESS: "success",
        WARNING: "warning",
        ERROR: "error",
    }
)

# Session key for storing messages
_SESSION_KEY = FLASH_KEY

#: Most messages a session holds pending. A flash message is written for the
#: next page; a session that never renders one (an API client, a loop of
#: redirects) would otherwise grow its list — and the cookie or row that
#: carries it — without end. Past the bound the oldest pending message goes.
MAX_PENDING_MESSAGES = FLASH_MAX_PENDING


def add_message(request: Any, level: int, text: str):
    """Add a flash message to the request's session.

    The message will be available on the next request (typically after redirect)
    and automatically cleared after retrieval. Messages below MESSAGE_LEVEL
    threshold are silently discarded.

    Each message carries an ``id``, which is how a page spends exactly the
    messages it showed. Under ``SessionAuth`` the add is recorded as a change
    the session store merges into the list it holds, so a message added by one
    request survives another request of the same session finishing after it.
    """
    min_level = get_setting("MESSAGE_LEVEL")
    if level < min_level:
        return
    message = {"id": token_hex(8), "level": level, "text": text}
    # dynamic-attr: request is Any — flash messages support both hyperdjango Request and Django HttpRequest; a session attr may be absent
    session = getattr(request, "session", None)
    if isinstance(session, FlashSession):
        session.add_flash(message)
        return
    messages = _get_message_store(request)
    _set_message_store(request, (messages + [message])[-MAX_PENDING_MESSAGES:])


def _spend_messages(request: Any, ids: list[str]) -> None:
    """Remove the messages with ``ids`` from the pending list."""
    # dynamic-attr: request is Any — as in add_message
    session = getattr(request, "session", None)
    if isinstance(session, FlashSession):
        session.spend_flash(ids)
        return
    spent = frozenset(ids)
    current = _get_message_store(request)
    # bounded: MAX_PENDING_MESSAGES plus what one handler added
    remaining = [m for m in current if m.get("id") not in spent]
    if len(remaining) != len(current):
        _set_message_store(request, remaining)


def get_level_tag(level: int) -> str:
    """Get the CSS class tag for a message level.

    Checks MESSAGE_TAGS setting first, then falls back to LEVEL_TAGS defaults.
    """
    custom_tags = get_setting("MESSAGE_TAGS")
    if custom_tags and level in custom_tags:
        return custom_tags[level]
    return LEVEL_TAGS.get(level, "")


def get_messages(request: Any, clear: bool = True) -> list[dict]:
    """Retrieve and optionally clear all flash messages.

    Returns a list of dicts: [{"id": "...", "level": 25, "text": "...", "tag": "success"}, ...]
    Messages are cleared by default after retrieval — exactly the ones
    returned, so a message another request adds meanwhile stays pending.
    The dicts are copies: annotating them never writes into the stored list.
    """
    messages = _get_message_store(request)
    if clear and messages:
        # bounded: MAX_PENDING_MESSAGES — the store is written only by add_message
        _spend_messages(request, [m["id"] for m in messages if "id" in m])
    # bounded: MAX_PENDING_MESSAGES — the store is written only by add_message
    return [{**m, "tag": get_level_tag(m["level"])} for m in messages]


# Convenience functions


def success(request: Any, text: str):
    """Add a success flash message."""
    add_message(request, SUCCESS, text)


def error(request: Any, text: str):
    """Add an error flash message."""
    add_message(request, ERROR, text)


def info(request: Any, text: str):
    """Add an info flash message."""
    add_message(request, INFO, text)


def warning(request: Any, text: str):
    """Add a warning flash message."""
    add_message(request, WARNING, text)


# ---------------------------------------------------------------------------
# Storage helpers — uses request.session or a per-request dict fallback
# ---------------------------------------------------------------------------


def _get_message_store(request: Any) -> list[dict]:
    """Get the messages list from the request's session."""
    # Try session-based storage first
    # dynamic-attr: request is Any — flash messages support both hyperdjango Request and Django HttpRequest; a session attr may be absent, which selects the per-request fallback below
    session = getattr(request, "session", None)
    if session is not None:
        if hasattr(session, "get"):
            return session.get(_SESSION_KEY, [])
        # dynamic-attr: non-dict session store — the flash key is a runtime string attribute on an arbitrary session proxy
        return getattr(session, _SESSION_KEY, [])

    # Fallback: per-request storage (won't survive redirects without middleware)
    if not hasattr(request, "_flash_messages"):
        request._flash_messages = []
    return request._flash_messages


def _set_message_store(request: Any, messages: list[dict]):
    """Store messages in the request's session."""
    # dynamic-attr: request is Any — flash messages support both hyperdjango Request and Django HttpRequest; a session attr may be absent, which selects the per-request fallback below
    session = getattr(request, "session", None)
    if session is not None:
        if hasattr(session, "__setitem__"):
            session[_SESSION_KEY] = messages
        else:
            # dynamic-attr: non-dict session store — the flash key is a runtime string attribute on an arbitrary session proxy
            setattr(session, _SESSION_KEY, messages)
        return

    request._flash_messages = messages


def _renders_page(request: Any, response: Any) -> bool:
    """Whether ``response`` is a page a person sees, where a flash message shows.

    A redirect, an error, a JSON answer, a static file, or a fragment fetched
    by script (htmx, ``X-Requested-With``) is not: a message consumed by one
    of those is a message nobody read.
    """
    status = response.status
    if status < 200 or status >= 300:
        return False
    content_type = response.content_type or ""
    if not content_type.startswith("text/html"):
        return False
    headers = request.headers
    if headers.get("hx-request"):
        return False
    return headers.get("x-requested-with", "").lower() != "xmlhttprequest"


class MessageMiddleware:
    """Middleware that loads flash messages into the request context.

    Adds `request._pending_messages` containing the list of pending messages.
    They are spent only by a response that shows them — a full HTML page — and
    only the ones this request was handed: a message added while it ran (for
    the redirect it answers with) stays for the next page, and an XHR, JSON,
    redirect or error response spends nothing. A handler that reads them itself
    with ``get_messages(request)`` spends them there, as always.

    Usage in middleware stack:
        app.add_middleware(MessageMiddleware)

    Then in templates:
        {% for msg in messages %}
            <div class="alert alert-{{ msg.level }}">{{ msg.text }}</div>
        {% endfor %}
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher}),
        reason=(
            "Flash messages live in request.session, which an identity "
            "establisher creates. Without one the store falls back to "
            "per-request memory and every message is lost across the "
            "redirect it was written for."
        ),
    )

    async def __call__(self, request, handler):
        # bounded: the store is written only by add_message, which keeps at
        # most MAX_PENDING_MESSAGES
        delivered = get_messages(request, clear=False)
        request._pending_messages = delivered
        response = await handler(request)
        if delivered and _renders_page(request, response):
            # Remove exactly the messages this request was handed, by id: the
            # ones the handler added since, or another request added to the
            # session meanwhile, carry other ids and stay.
            # bounded: MAX_PENDING_MESSAGES, as above
            _spend_messages(request, [m["id"] for m in delivered if "id" in m])
        return response
