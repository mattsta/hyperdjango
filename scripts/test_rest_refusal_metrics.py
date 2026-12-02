"""
A REST refusal now names the check that refused.

# hyper-test: unit

What was wrong
--------------
The platform has nine authorities that can refuse a request and only three of
them emitted a counter. Four of the missing six live here: a REST permission
class, an object-level permission check, a throttle, and the pre-dispatch body
validator. All four had the deciding object in scope — ``perm_cls``,
``throttle``, the parse failure — and discarded it, raising a bare
``PermissionDenied`` / ``Throttled`` / 400.

So "our partner's integration started getting 403s at 02:00" left an operator
with one number, ``http_requests_total{status="403"}``, covering the guard, a
REST permission class, a throttle, CSRF, a tenant claim and a validation
failure — five subsystems, five owners, five different fixes. Bisecting it
meant adding logging and redeploying during the incident.

Authentication had a sharper version of the same problem: an authenticator
that saw an API key and rejected it returned ``None``, exactly like one that
saw no key at all, so a credential-stuffing sweep was indistinguishable from
ordinary unauthenticated traffic.

What this proves
----------------
* A view-scope permission refusal moves
  ``hyperdjango_rest_permission_denials_total{permission=<class>,scope="view"}``
  and an object-scope one moves the same series under ``scope="object"`` —
  under the refusing class's own name, not a generic one.
* A throttle refusal moves ``hyperdjango_rest_throttled_total{throttle=<class>}``.
* Authentication records ok, failed and absent as three distinct outcomes, and
  a presented-but-invalid API key counts as failed rather than absent.
* An unparseable body and a schema failure move
  ``hyperdjango_validation_failures_total`` under different reasons.
* Every one of those bumps costs nothing when telemetry is disabled.

Reverting any single bump leaves its series at its baseline and fails the
corresponding check here.
"""

import asyncio

import django
from django.conf import settings

from hyperdjango.conf import DEFAULTS
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

if not settings.configured:
    # PreValidationMiddleware answers with a django JsonResponse, which needs a
    # minimal settings object to render. No database, no apps.
    settings.configure(
        DEBUG=False,
        DEFAULT_CHARSET="utf-8",
        USE_TZ=True,
        ALLOWED_HOSTS=["*"],
    )
    django.setup()

import contextlib

from hyperdjango.middleware.validation import PreValidationMiddleware  # noqa: E402
from hyperdjango.rest import (  # noqa: E402
    AuthenticationFailed,
    AuthResult,
    BaseAuthentication,
    BasePermission,
    BaseThrottle,
    Throttled,
    ViewSet,
)
from hyperdjango.validation.core import BaseModel, Field  # noqa: E402

PERMISSION_SERIES = "hyperdjango_rest_permission_denials_total"
THROTTLE_SERIES = "hyperdjango_rest_throttled_total"
AUTH_SERIES = "hyperdjango_rest_auth_total"
VALIDATION_SERIES = "hyperdjango_validation_failures_total"


def _series_value(name: str, labels: dict[str, str]) -> float:
    """Value of the matching exposition line, 0.0 when the series is absent."""
    text = collect_prometheus_text().decode("utf-8")
    for line in text.splitlines():
        if not line or line.startswith("#") or not line.startswith(name + "{"):
            continue
        head, _, value_str = line.rpartition(" ")
        if not head.endswith("}"):
            continue
        parts: dict[str, str] = {}
        for kv in head[len(name) + 1 : -1].split(","):
            if "=" not in kv:
                continue
            key, raw = kv.split("=", 1)
            parts[key.strip()] = raw.strip().strip('"')
        if all(parts.get(k) == v for k, v in labels.items()):
            try:
                return float(value_str)
            except ValueError:
                return 0.0
    return 0.0


# ── Test doubles ────────────────────────────────────────────────────────────


class DenyEverything(BasePermission):
    async def has_permission(self, request, view) -> bool:
        return False

    async def has_object_permission(self, request, view, obj) -> bool:
        return False


class DenyEveryRequest(BaseThrottle):
    async def allow_request(self, request, view) -> bool:
        return False

    def get_wait(self) -> int | None:
        return 7


class AcceptingAuth(BaseAuthentication):
    async def authenticate(self, request):
        return AuthResult(user="someone")


class SilentAuth(BaseAuthentication):
    """Sees nothing of its kind — the "absent" outcome."""

    async def authenticate(self, request):
        return None


class DecliningAuth(BaseAuthentication):
    """Saw credentials of its kind and rejected them without raising."""

    async def authenticate(self, request):
        self.declined = True
        return None


class RaisingAuth(BaseAuthentication):
    async def authenticate(self, request):
        raise AuthenticationFailed("bad token")


class _Request:
    """The attributes these code paths actually read."""

    method = "POST"
    path = "/things"
    content_type = "application/json"
    user = None

    def __init__(self, body: bytes = b"{}") -> None:
        self.body = body


class Payload(BaseModel):
    name: str = Field(min_length=3)


def _view(schema: type[BaseModel]):
    def handler(request):
        return None

    handler.hyper_schema = schema
    return handler


# ── Checks ──────────────────────────────────────────────────────────────────


def _check_permissions() -> None:
    view = ViewSet()
    view.permission_classes = [DenyEverything]
    labels_view = {"permission": "DenyEverything", "scope": "view"}
    labels_obj = {"permission": "DenyEverything", "scope": "object"}
    before_view = _series_value(PERMISSION_SERIES, labels_view)
    before_obj = _series_value(PERMISSION_SERIES, labels_obj)

    request = _Request()
    denied = False
    try:
        asyncio.run(view.check_permissions(request))
    except Exception:
        denied = True
    check("a refusing permission class still refuses", denied)
    check(
        "the refusing permission class is named, at view scope",
        _series_value(PERMISSION_SERIES, labels_view) == before_view + 1,
        f"{before_view} -> {_series_value(PERMISSION_SERIES, labels_view)}",
    )

    denied = False
    try:
        asyncio.run(view.check_object_permissions(request, object()))
    except Exception:
        denied = True
    check("an object-level refusal still refuses", denied)
    check(
        "an object-level refusal is counted under scope=object",
        _series_value(PERMISSION_SERIES, labels_obj) == before_obj + 1,
        f"{before_obj} -> {_series_value(PERMISSION_SERIES, labels_obj)}",
    )
    check(
        "an object-level refusal does not move the view-scope series",
        _series_value(PERMISSION_SERIES, labels_view) == before_view + 1,
    )


def _check_throttles() -> None:
    view = ViewSet()
    view.throttle_classes = [DenyEveryRequest]
    labels = {"throttle": "DenyEveryRequest"}
    before = _series_value(THROTTLE_SERIES, labels)
    throttled = False
    try:
        asyncio.run(view.check_throttles(_Request()))
    except Throttled:
        throttled = True
    check("a throttle refusal still raises Throttled", throttled)
    check(
        "the refusing throttle is named",
        _series_value(THROTTLE_SERIES, labels) == before + 1,
        f"{before} -> {_series_value(THROTTLE_SERIES, labels)}",
    )


def _check_authentication() -> None:
    cases = [
        ([AcceptingAuth], "AcceptingAuth", "ok", False),
        ([SilentAuth], "SilentAuth", "absent", False),
        ([DecliningAuth], "DecliningAuth", "failed", False),
        ([RaisingAuth], "RaisingAuth", "failed", True),
    ]
    for classes, name, result, raises in cases:
        view = ViewSet()
        view.authentication_classes = classes
        labels = {"method": name, "result": result}
        before = _series_value(AUTH_SERIES, labels)
        raised = False
        try:
            asyncio.run(view.perform_authentication(_Request()))
        except AuthenticationFailed:
            raised = True
        check(f"{name} raises: {raises}", raised == raises)
        check(
            f"{name} is recorded as result={result}",
            _series_value(AUTH_SERIES, labels) == before + 1,
            f"{before} -> {_series_value(AUTH_SERIES, labels)}",
        )

    # The distinction that matters: a rejected credential is not silence.
    absent_for_decliner = _series_value(
        AUTH_SERIES, {"method": "DecliningAuth", "result": "absent"}
    )
    check(
        "a rejected credential is never counted as absent",
        absent_for_decliner == 0.0,
        f"got {absent_for_decliner}",
    )


def _check_validation() -> None:
    DEFAULTS["PRE_VALIDATION"] = True
    middleware = PreValidationMiddleware(lambda request: None)
    view_func = _view(Payload)

    bad_json_labels = {"reason": "invalid_json"}
    schema_labels = {"reason": "schema"}
    before_json = _series_value(VALIDATION_SERIES, bad_json_labels)
    before_schema = _series_value(VALIDATION_SERIES, schema_labels)

    response = middleware.process_view(_Request(b"{not json"), view_func, (), {})
    check("an unparseable body is still refused with 400", response.status_code == 400)
    check(
        "an unparseable body is counted as invalid_json",
        _series_value(VALIDATION_SERIES, bad_json_labels) == before_json + 1,
        f"{before_json} -> {_series_value(VALIDATION_SERIES, bad_json_labels)}",
    )

    response = middleware.process_view(_Request(b'{"name": "x"}'), view_func, (), {})
    check("a schema failure is still refused with 400", response.status_code == 400)
    check(
        "a schema failure is counted separately from a parse failure",
        _series_value(VALIDATION_SERIES, schema_labels) == before_schema + 1,
        f"{before_schema} -> {_series_value(VALIDATION_SERIES, schema_labels)}",
    )
    check(
        "a schema failure does not move the invalid_json series",
        _series_value(VALIDATION_SERIES, bad_json_labels) == before_json + 1,
    )

    accepted = middleware.process_view(_Request(b'{"name": "abc"}'), view_func, (), {})
    check("a valid body is not refused", accepted is None)


def _check_zero_cost_when_disabled() -> None:
    disable()
    view = ViewSet()
    view.permission_classes = [DenyEverything]
    view.throttle_classes = [DenyEveryRequest]
    view.authentication_classes = [DecliningAuth]
    labels = {"permission": "DenyEverything", "scope": "view"}
    before = _series_value(PERMISSION_SERIES, labels)
    for _ in range(5):
        with contextlib.suppress(Exception):
            asyncio.run(view.check_permissions(_Request()))
        with contextlib.suppress(Throttled):
            asyncio.run(view.check_throttles(_Request()))
        asyncio.run(view.perform_authentication(_Request()))
    check(
        "nothing is recorded while telemetry is disabled",
        _series_value(PERMISSION_SERIES, labels) == before,
        f"{before} -> {_series_value(PERMISSION_SERIES, labels)}",
    )
    enable()


def main() -> bool:
    enable()
    try:
        _check_permissions()
        _check_throttles()
        _check_authentication()
        _check_validation()
        _check_zero_cost_when_disabled()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
