"""
Pre-view validation middleware.

Validates incoming request data (JSON body, query params) using the validation
engine before the view is called. Invalid requests get a 400 response — the
framework's one status for a rejected request body — without touching the view
layer.

Usage:
    # settings.py
    MIDDLEWARE = [
        'hyperdjango.middleware.validation.PreValidationMiddleware',
        ...
    ]
    HYPERDJANGO_PRE_VALIDATION = True
"""

from typing import ClassVar

from django.http import JsonResponse

from hyperdjango.conf import WRITE_METHODS, get_setting
from hyperdjango.middleware.ordering import MiddlewareOrder
from hyperdjango.native import fast_json_loads
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.validation.core.validator import (
    ValidationError as DhiValidationError,
)
from hyperdjango.validation.core.validator import (
    ValidationErrors as DhiValidationErrors,
)
from hyperdjango.validation.core.validator import (
    errors_by_field,
)

# The two 400s answered here were the only record that a request had been
# refused at this layer, and a 400 in the HTTP metric says nothing about which
# of the platform's refusal authorities produced it. `reason` separates a body
# that was not JSON at all — a broken client, or the wrong content type — from
# one that parsed and then failed the view's schema, which is contract drift.
# Two different conversations, with two different people.
_validation_failures_total = _tel_metrics.CounterVec(
    "hyperdjango_validation_failures_total",
    "Request bodies refused before dispatch. reason=invalid_json is a body "
    "that would not parse; reason=schema is one that parsed and then failed "
    "the view's declared schema.",
    label_names=("reason",),
)

_REASON_INVALID_JSON = "invalid_json"
_REASON_SCHEMA = "schema"


def _format_errors(
    exc: DhiValidationError | DhiValidationErrors,
) -> dict[str, list[str]]:
    """Group validation failures by the field that produced them.

    The same map the response boundary builds for a validation failure raised
    anywhere else (:func:`errors_by_field`), so a request body refused here and
    a write refused at ``save()`` carry the same ``errors`` shape.
    """
    return errors_by_field(exc)


class PreValidationMiddleware:
    """Validates JSON request bodies against a schema before view dispatch.

    For JSON API endpoints this rejects malformed requests at the middleware
    layer, so the view is never entered and never has to re-check its input.

    Views can opt-in by setting a `hyper_schema` attribute:

        from hyperdjango.validation.core import BaseModel, Field

        class CreateUserSchema(BaseModel):
            name: str = Field(min_length=1, max_length=100)
            email: EmailStr

        def create_user(request):
            ...
        create_user.hyper_schema = CreateUserSchema
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: it validates the request body against a schema "
            "before dispatch and reads nothing another middleware establishes."
        )
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        """Validate request body against the view's hyper_schema if present.

        PRE_VALIDATION is the switch for this whole behaviour. It is read here,
        at the only place that does any work, so turning it off means a view's
        ``hyper_schema`` is never consulted and the view sees the raw request —
        which is what the setting promises.
        """
        if not get_setting("PRE_VALIDATION"):
            return None

        # dynamic-attr: optional marker attribute users attach to their view function; absent on unvalidated views
        schema = getattr(view_func, "hyper_schema", None)
        if schema is None:
            return None

        # Only validate POST/PUT/PATCH with JSON body
        if request.method not in WRITE_METHODS:
            return None

        content_type = request.content_type or ""
        if "json" not in content_type:
            return None

        try:
            body = fast_json_loads(request.body)
        except ValueError:
            # Counted before the response is built, so a refusal is recorded
            # even if response construction then fails.
            _validation_failures_total.inc_tuple((_REASON_INVALID_JSON,))
            return JsonResponse(
                {"detail": "Invalid JSON body", "status": 400},
                status=400,
            )

        try:
            validated = schema.model_validate(body)
            # Attach validated data to request for the view to use
            request.hyper_validated = validated
            request.hyper_data = validated.model_dump()
        except (DhiValidationError, DhiValidationErrors) as e:
            _validation_failures_total.inc_tuple((_REASON_SCHEMA,))
            errors = _format_errors(e)
            return JsonResponse(
                {"detail": "Validation error", "status": 400, "errors": errors},
                status=400,
            )

        return None
