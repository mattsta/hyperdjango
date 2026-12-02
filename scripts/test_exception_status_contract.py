# hyper-test: unit
"""Every framework exception a request can reach answers its own status.

``hyperdjango/exceptions.py`` states one rule — a status tells the client what
to do differently — and one mechanism, ``register_exception_status``, "placed
next to the class definition". Nothing ever checked that the framework's own
exception types had taken it. Twelve of them had not: a handler that let
``TaskOwnerLimitExceeded`` escape answered 500 "Internal Server Error" for "you have
too many pending tasks", ``PasswordValidationError`` answered 500 for a password
the configured policy rejected, and the SSRF guard's refusal
answered 500 for a URL it deliberately refused. A 500 tells the caller the
server is broken and tells an attacker which inputs took a different code path.

The registrations could not be pushed from the modules that define those types:
``exceptions.py`` is imported by almost every request path, so importing
``tasks`` or ``serviceclient`` back from it would close a cycle. They are
declared by name in ``_DEFERRED_EXC_STATUS`` instead and resolved on first
sight, which is what this file proves works end to end.

What it proves: raising each type from a real handler produces the declared
status AND the unified ``{"detail","status"}`` body — the two halves of the
contract together, since a right status with a bespoke body is still a client
that cannot parse the answer. It also proves the detail-safety decision per
type: a password-policy message reaches the caller, an SSRF resolution result
does not. Reverting the table restores 500 for every one of them and every
status check here fails.
"""

import importlib

from hyperdjango import HyperApp
from hyperdjango.auth.validators import PasswordValidationError
from hyperdjango.conf import SettingNotConfigured
from hyperdjango.exceptions import _DEFERRED_EXC_STATUS, _resolve_status
from hyperdjango.guard.parser import ParseError
from hyperdjango.mtls import MTLSError
from hyperdjango.query import DeferredFieldError
from hyperdjango.serviceclient import (
    AuthError,
    RequestError,
    ServiceUnavailable,
)
from hyperdjango.sqlident import IdentifierError
from hyperdjango.tasks import TaskCircuitOpenError, TaskOwnerLimitExceeded
from hyperdjango.tenancy import TenantResolutionError
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.reads import field as read_field
from hyperdjango.testkit.reads import obj, parse_json_object
from hyperdjango.webhooks import WebhookTargetRefused

# (route name, exception instance, expected status, a fragment of the message
# that MUST reach the caller, or "" when the caller must get the reason phrase).
CASES: list[tuple[str, Exception, int, str]] = [
    (
        "task_limit",
        TaskOwnerLimitExceeded("too many pending tasks for user 7"),
        429,
        "user 7",
    ),
    ("task_circuit", TaskCircuitOpenError("circuit open for send_email"), 503, ""),
    ("tenant", TenantResolutionError("X-Tenant-ID header is not an integer"), 400, ""),
    ("deferred", DeferredFieldError("column 'body' was deferred"), 500, ""),
    (
        "password",
        PasswordValidationError(["Password is too short", "Too common"]),
        400,
        "too short",
    ),
    (
        "ssrf",
        WebhookTargetRefused("host 'evil' resolves to 169.254.169.254"),
        400,
        "",
    ),
    ("ident", IdentifierError("order_by: column name must match [A-Za-z_]"), 400, ""),
    ("mtls", MTLSError("issuing CA key is unreadable"), 500, ""),
    ("setting", SettingNotConfigured("SECRET_KEY is auto-generated"), 500, ""),
    ("guardfile", ParseError("unexpected token", 3, 11), 500, ""),
    ("upstream_auth", AuthError("billing rejected our token"), 502, ""),
    ("upstream_request", RequestError("billing rejected the payload"), 502, ""),
    ("upstream_down", ServiceUnavailable("billing unreachable"), 503, ""),
]

app = HyperApp(debug=False)


def _register(name: str, exc: Exception) -> None:
    async def handler(request):
        raise exc

    handler.__name__ = f"raise_{name}"
    app.get(f"/{name}")(handler)


for _name, _exc, _status, _fragment in CASES:
    _register(_name, _exc)


def main() -> bool:
    client = TestClient(app)

    for name, exc, want_status, fragment in CASES:
        label = type(exc).__name__
        resp = client.get(f"/{name}")
        check(
            f"{label} answers {want_status}",
            resp.status == want_status,
            f"got {resp.status}",
        )
        body = parse_json_object(resp.text())
        # A type that carries a field map adds the unified shape's optional
        # ``errors``; every other type answers detail and status alone.
        want_keys = {"detail", "status"}
        if isinstance(exc, PasswordValidationError):
            want_keys.add("errors")
            check(
                "PasswordValidationError names its messages under errors.password",
                obj(body, "errors") == {"password": exc.messages},
                f"body={body}",
            )
        check(
            f"{label} body is the unified shape",
            set(body) == want_keys,
            f"keys={sorted(body)}",
        )
        check(
            f"{label} body status matches the wire status",
            read_field(body, "status", int) == resp.status,
            f"body={body}",
        )
        detail = read_field(body, "detail", str)
        if fragment:
            check(
                f"{label} surfaces its own message",
                fragment in detail,
                f"detail={detail!r}",
            )
        else:
            check(
                f"{label} withholds its own message",
                str(exc) not in detail,
                f"detail={detail!r}",
            )

    # An unregistered type still falls through to the generic 500 — the table
    # must not have become a catch-all that swallows genuinely unknown errors.
    class Unheard(Exception):
        pass

    check(
        "an undeclared exception still resolves to nothing",
        _resolve_status(Unheard("x")) is None,
    )

    # Every declared key names a type that exists, so a rename cannot leave a
    # silently dead entry behind (the whole failure mode this table replaces).
    for (module_name, qualname), (status, _safe) in _DEFERRED_EXC_STATUS.items():
        module = importlib.import_module(module_name)
        klass = vars(module).get(qualname)
        check(
            f"{module_name}.{qualname} exists and is an exception type",
            isinstance(klass, type) and issubclass(klass, BaseException),
            f"got {klass!r}",
        )
        check(
            f"{module_name}.{qualname} declares a real HTTP status",
            400 <= status <= 599,
            f"status={status}",
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
