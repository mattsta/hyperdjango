"""
View shortcuts — convenience functions for common view patterns.

Django-equivalent shortcuts adapted for HyperDjango's async-first architecture.
All functions work with HyperDjango's Model, QuerySet, Request, and Response classes.

Usage:
    from hyperdjango.shortcuts import render, redirect, get_object_or_404

    @app.get("/articles/{id:int}")
    async def article_detail(request, id: int):
        article = await get_object_or_404(Article, id=id)
        return render(request, "articles/detail.html", {"article": article})

    @app.post("/articles/{id:int}/delete")
    async def article_delete(request, id: int):
        article = await get_object_or_404(Article, id=id)
        await article.delete()
        return redirect("/articles/")
"""

import functools
from dataclasses import dataclass

from hyperdjango.exceptions import HTTPException
from hyperdjango.response import Response, allow_header
from hyperdjango.standalone_middleware import merge_vary


async def get_object_or_404(model_class, db=None, **kwargs):
    """Get a single model instance or raise HTTP 404.

    Equivalent to Django's get_object_or_404(). Calls QuerySet.get()
    and converts DoesNotExist/MultipleObjectsReturned to 404.

    Args:
        model_class: Model class to query.
        db: Optional database connection.
        **kwargs: Filter arguments passed to QuerySet.filter().get().

    Returns:
        Model instance.

    Raises:
        HTTPException: 404 if object not found or multiple found.

    Usage:
        article = await get_object_or_404(Article, id=42)
        article = await get_object_or_404(Article, slug="hello-world")
    """
    try:
        return await model_class.objects.filter(**kwargs).get(db=db)
    except model_class.DoesNotExist:
        raise HTTPException(
            404,
            f"{model_class.__name__} matching query does not exist.",
        )
    except model_class.MultipleObjectsReturned:
        raise HTTPException(
            404,
            f"Multiple {model_class.__name__} objects returned.",
        )


async def get_list_or_404(model_class, db=None, **kwargs):
    """Get a list of model instances or raise HTTP 404 if empty.

    Equivalent to Django's get_list_or_404(). Calls QuerySet.filter()
    and raises 404 if the result is empty.

    Args:
        model_class: Model class to query.
        db: Optional database connection.
        **kwargs: Filter arguments passed to QuerySet.filter().

    Returns:
        List of model instances.

    Raises:
        HTTPException: 404 if no objects match.

    Usage:
        articles = await get_list_or_404(Article, published=True)
    """
    results = await model_class.objects.filter(**kwargs).all(db=db)
    if not results:
        raise HTTPException(
            404,
            f"No {model_class.__name__} objects match the given query.",
        )
    return results


def redirect(
    to: str, *, permanent: bool = False, status: int | None = None
) -> Response:
    """Create a redirect response.

    Equivalent to Django's redirect(). Returns an HTTP redirect response.

    Args:
        to: URL string to redirect to.
        permanent: If True, use 301 (permanent redirect). Default 302 (temporary).
        status: Explicit status code override. If provided, overrides `permanent`.

    Returns:
        Response with redirect status and Location header.

    Usage:
        return redirect("/articles/")
        return redirect("/new-location/", permanent=True)
        return redirect("/articles/42/", status=307)  # preserve method
    """
    if status is None:
        status = 301 if permanent else 302
    return Response.redirect(to, status=status)


def render(
    request,
    template_name: str,
    context: dict[str, object] | None = None,
    *,
    status: int = 200,
    content_type: str = "text/html; charset=utf-8",
) -> Response:
    """Render a template with context and return an HTML response.

    Equivalent to Django's render(). Loads the template, renders it with
    the given context, and returns a Response.

    Requires that the app has a template engine configured (templates_dir
    or explicit TemplateEngine).

    Args:
        request: The current Request object. Used to access the app's template engine.
        template_name: Path to the template file (e.g., "articles/detail.html").
        context: Dictionary of template variables. Defaults to empty dict.
        status: HTTP status code. Default 200.
        content_type: Response content type. Default "text/html; charset=utf-8".
            The body is UTF-8, so a text type without a charset gains
            "; charset=utf-8" and one naming another charset is refused.

    Returns:
        Response with the rendered body under the requested content type.

    Usage:
        return render(request, "articles/list.html", {"articles": articles})
        return render(request, "errors/custom.html", {"error": msg}, status=400)
    """
    # The app's render, for this request: its context processors (user,
    # is_staff, csrf_token, messages, …) under ``context``, as Django's does.
    app = request.app
    return app.render(
        template_name,
        context,
        status=status,
        request=request,
        content_type=content_type,
    )


# ── HTTP method decorators ─────────────────────────────────────────────────


def require_http_methods(methods: list[str]):
    """Decorator that restricts a view to specific HTTP methods.

    Returns 405 Method Not Allowed with an Allow header if the method
    doesn't match.

    Usage:
        @app.route("/items/{id:int}")
        @require_http_methods(["GET", "POST"])
        async def item_view(request, id: int):
            ...
    """
    allowed = {m.upper() for m in methods}
    allow = allow_header(allowed)

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(request, *args, **kwargs):
            if request.method not in allowed:
                # Unified error body; the allowed methods are carried by the
                # HTTP-correct Allow header, not a bespoke body field.
                return Response.error(405, headers={"Allow": allow})
            return await func(request, *args, **kwargs)

        return wrapper

    return decorator


def require_GET(func):
    """Decorator that restricts a view to GET (and HEAD) only."""
    return require_http_methods(["GET", "HEAD"])(func)


def require_POST(func):
    """Decorator that restricts a view to POST only."""
    return require_http_methods(["POST"])(func)


def require_safe(func):
    """Decorator that restricts a view to safe methods (GET, HEAD)."""
    return require_http_methods(["GET", "HEAD"])(func)


# ── Security decorators ────────────────────────────────────────────────────


def xframe_options_deny(func):
    """Set X-Frame-Options: DENY on the response."""

    @functools.wraps(func)
    async def wrapper(request, *args, **kwargs):
        response = await func(request, *args, **kwargs)
        response.headers["X-Frame-Options"] = "DENY"
        return response

    return wrapper


def xframe_options_sameorigin(func):
    """Set X-Frame-Options: SAMEORIGIN on the response."""

    @functools.wraps(func)
    async def wrapper(request, *args, **kwargs):
        response = await func(request, *args, **kwargs)
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        return response

    return wrapper


def xframe_options_exempt(func):
    """Remove X-Frame-Options header (allow framing from any origin)."""

    @functools.wraps(func)
    async def wrapper(request, *args, **kwargs):
        response = await func(request, *args, **kwargs)
        # Both spellings: Response.headers is a plain dict, so the header a
        # middleware set is dropped whichever way it spelled it. (The two
        # serializers fold names once per response; the map itself does not,
        # because that would put Python on every header write of every request.)
        response.headers.pop("X-Frame-Options", None)
        response.headers.pop("x-frame-options", None)
        return response

    return wrapper


#: What an error report substitutes for a value declared sensitive.
SENSITIVE_MASK = "********"


@dataclass(frozen=True, slots=True)
class SensitiveNames:
    """The set of names one handler declared sensitive.

    ``mask_everything`` is the no-argument decorator form (``@sensitive_variables()``):
    every name is masked, whatever it is called. It is a separate flag rather
    than a magic member of ``names`` so a parameter literally named like the
    sentinel cannot widen or narrow the policy.
    """

    names: frozenset[str] = frozenset()
    mask_everything: bool = False

    def declares_anything(self) -> bool:
        return self.mask_everything or bool(self.names)

    def is_sensitive(self, name: str) -> bool:
        return self.mask_everything or name in self.names

    def mask(self, name: str, value: str) -> str:
        """Return ``value``, or the mask when ``name`` was declared sensitive."""
        return SENSITIVE_MASK if self.is_sensitive(name) else value

    def merge(self, other: SensitiveNames) -> SensitiveNames:
        return SensitiveNames(
            names=self.names | other.names,
            mask_everything=self.mask_everything or other.mask_everything,
        )


#: Declared nothing — the result for an undecorated handler.
NO_SENSITIVE_NAMES = SensitiveNames()


def _make_sensitive_decorator(attr_name: str, declared: tuple[str, ...]):
    """Build a decorator that tags a WRAPPER with a SensitiveNames declaration.

    The declaration is attached to a fresh wrapper rather than to the handler
    itself: mutating the original would change the behaviour of every other
    reference to that same function object, including one registered on an
    unrelated route.
    """
    names = SensitiveNames(names=frozenset(declared), mask_everything=not declared)

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(request, *args, **kwargs):
            return await func(request, *args, **kwargs)

        # dynamic-attr: one decorator factory serves both marker names, so the
        # attribute being stamped is chosen by the caller, not known statically.
        setattr(wrapper, attr_name, names)
        return wrapper

    return decorator


def sensitive_variables(*variables):
    """Mark handler variables as sensitive — masked in error reports.

    With no arguments every name is masked. The declaration is read by the
    debug error page, which substitutes ``SENSITIVE_MASK`` for the value of any
    declared name it would otherwise echo back.

    Usage:
        @sensitive_variables("password", "credit_card")
        async def process_payment(request):
            ...
    """
    return _make_sensitive_decorator("_sensitive_variables", variables)


def sensitive_post_parameters(*parameters):
    """Mark POST parameters as sensitive — masked in error reports.

    With no arguments every submitted parameter is masked.

    Usage:
        @sensitive_post_parameters("password", "token")
        async def login(request):
            ...
    """
    return _make_sensitive_decorator("_sensitive_post_parameters", parameters)


def declared_sensitive_variables(handler) -> SensitiveNames:
    """Read a handler's ``@sensitive_variables`` declaration."""
    # dynamic-attr: probing an arbitrary user handler for an OPTIONAL marker our
    # decorator attaches; an undecorated callable simply does not have it.
    return getattr(handler, "_sensitive_variables", NO_SENSITIVE_NAMES)


def declared_sensitive_post_parameters(handler) -> SensitiveNames:
    """Read a handler's ``@sensitive_post_parameters`` declaration."""
    # dynamic-attr: same optional-marker probe as above.
    return getattr(handler, "_sensitive_post_parameters", NO_SENSITIVE_NAMES)


def never_cache(func):
    """Set Cache-Control headers to prevent caching."""

    @functools.wraps(func)
    async def wrapper(request, *args, **kwargs):
        response = await func(request, *args, **kwargs)
        response.headers["Cache-Control"] = (
            "max-age=0, no-cache, no-store, must-revalidate, private"
        )
        response.headers["Expires"] = "0"
        response.headers["Pragma"] = "no-cache"
        return response

    return wrapper


def vary_on_headers(*headers):
    """Add Vary header for cache key variation.

    Each name is merged through ``merge_vary``: added once, case-insensitively,
    into whichever spelling of the header a middleware or the handler already
    wrote — never a second ``Vary`` beside a ``vary``, never a name twice.

    Usage:
        @vary_on_headers("Cookie", "Accept-Language")
        async def my_view(request):
            ...
    """

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(request, *args, **kwargs):
            response = await func(request, *args, **kwargs)
            for name in headers:
                merge_vary(response, name)
            return response

        return wrapper

    return decorator


def vary_on_cookie(func):
    """Add Vary: Cookie header for cache key variation."""
    return vary_on_headers("Cookie")(func)
