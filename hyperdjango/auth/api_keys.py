"""
API key authentication decided by the application's own callable.

A key that belongs to somebody is a model: ``UserAPIKeyAuth`` (a key is its
platform user) or ``OrgAPIKeyAuth`` (a key is its organization member) verify a
signed key, cache it, revoke it and make it the request's principal. This
middleware is the remaining case — keys held somewhere the platform does not
own, such as an external identity service — where the application answers
"is this key valid" with ``validate_func`` and the request carries
``api_key`` / ``api_key_valid`` for ``Require.api_key()``.

There is no static key set. A fixed set of accepted keys named nobody (the
request stayed anonymous), could not be revoked one caller at a time, and in
the one service that used it was a per-process random setting nothing
refused in production.
"""

from collections.abc import Awaitable, Callable
from typing import ClassVar

from hyperdjango.extensions import require_async_callable
from hyperdjango.middleware.ordering import IdentityEstablisher, MiddlewareOrder


class APIKeyAuth(IdentityEstablisher):
    """API key authentication through the application's ``validate_func``.

    Reads the key from ``header`` (and ``query_param`` when given) and sets
    ``request.api_key`` and ``request.api_key_valid`` from
    ``await validate_func(key)``. It establishes no user: a key that belongs
    to an account is a ``UserAPIKeyMixin`` / ``OrgAPIKeyMixin`` model and its
    middleware.

    Declares the :class:`IdentityEstablisher` capability: it is one of the
    things that decide who the caller is, so everything that reads the caller
    must be registered after it.

    Usage:
        async def known_to_the_gateway(key: str) -> bool:
            return await gateway.check(key)

        app.use(APIKeyAuth(validate_func=known_to_the_gateway))
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it reads the request's own header or query "
            "parameter and establishes the identity everything else orders "
            "itself against."
        )
    )

    def __init__(
        self,
        *,
        validate_func: Callable[[str], Awaitable[bool]],
        header: str = "x-api-key",
        query_param: str | None = None,
    ):
        if validate_func is None:
            raise TypeError(
                "APIKeyAuth needs validate_func: an async callable that answers "
                "whether a key is valid (a key an account owns is a "
                "UserAPIKeyMixin / OrgAPIKeyMixin model and its middleware)"
            )
        require_async_callable(validate_func, owner="APIKeyAuth", param="validate_func")
        self.validate_func = validate_func
        self.header = header.lower()
        self.query_param = query_param

    async def __call__(self, request, call_next):
        api_key = request.headers.get(self.header)
        if api_key is None and self.query_param:
            api_key = request.query(self.query_param)

        if api_key:
            request.api_key = api_key
            request.api_key_valid = await self.validate_func(api_key)
        else:
            request.api_key = None
            request.api_key_valid = False

        return await call_next(request)
