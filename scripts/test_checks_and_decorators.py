"""
Tests for system checks, security decorators, and query instrumentation.
"""

# hyper-test: unit

import asyncio
import contextlib
import sys

passed = 0
failed = 0
errors: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    global passed, failed
    if condition:
        passed += 1
    else:
        failed += 1
        msg = f"  FAIL: {name}"
        if detail:
            msg += f" — {detail}"
        errors.append(msg)
        print(msg)


loop = asyncio.new_event_loop()

# ── System checks, which the doctor is ─────────────────────────────────────
#
# The platform used to carry two diagnostic frameworks. One ran: `hyper doctor`,
# with a registry, categories, plugin discovery, three output modes and a CI
# mode. The other was a decorator, a registry and six built-in checks that
# nothing ever called, documented with a CLI flag that did not exist — and every
# one of its six checks had a doctor twin that DID run. It is gone; this is the
# surviving one, exercised the way an author of a new check would use it.

print("=== System Checks ===")


from hyperdjango.doctor import (  # noqa: E402
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
    run_doctor,
)
from hyperdjango.doctor._checks_config import check_email_backend  # noqa: E402
from hyperdjango.testkit import override_setting  # noqa: E402

_PROBE_CATEGORY = "config"
_PROBE_NAME = "checks_and_decorators_probe"


@doctor_check(_PROBE_CATEGORY, _PROBE_NAME, order=999)
def _probe(ctx: DoctorContext) -> list[CheckResult]:
    """A check registered the way an author registers one, which must RUN."""
    return [
        CheckResult(
            name=_PROBE_NAME,
            category=_PROBE_CATEGORY,
            status=CheckStatus.FAIL,
            message="the probe check ran",
            hint="this check exists to prove registration reaches the runner",
        )
    ]


_report = run_doctor(skip_db=True)
_all_results = [r for cat in _report.categories for r in cat.checks]
_probe_results = [r for r in _all_results if r.name == _PROBE_NAME]

check("registered_check_runs", len(_probe_results) == 1)
check(
    "registered_check_failure_is_reported",
    len(_probe_results) == 1 and _probe_results[0].status == CheckStatus.FAIL,
)
check("registered_check_counts_as_failed", _report.total_failed >= 1)
check(
    "registered_check_is_in_its_category",
    any(
        cat.name == _PROBE_CATEGORY and any(r.name == _PROBE_NAME for r in cat.checks)
        for cat in _report.categories
    ),
)
check("doctor_ran_more_than_the_probe", len(_all_results) > 1)


# ── Mail backend deploy check ──────────────────────────────────────────────
#
# The console and memory backends report success without delivering anything.
# A production deploy left on one of them silently discards every
# password-reset and notification email, with nothing to show for it anywhere.


def _email_check(**overrides: object) -> list[CheckResult]:
    """Run the check with these settings, whatever tier the runner used.

    get_setting resolves Django override -> HYPER_* env -> DEFAULTS, and the
    test runner exports HYPER_DEBUG=1 into every subprocess, so patching
    DEFAULTS alone is invisible for DEBUG. override_setting sits above all four
    tiers.
    """
    with contextlib.ExitStack() as stack:
        for name, value in overrides.items():
            stack.enter_context(override_setting(name, value))
        return check_email_backend(DoctorContext(skip_db=True))


for dev_backend in ("console", "memory", "CONSOLE", " memory "):
    label = dev_backend.strip().lower()
    result = _email_check(DEBUG=False, EMAIL_BACKEND=dev_backend)
    check(f"email_backend_{label}_flagged", len(result) == 1)
    check(
        f"email_backend_{label}_is_not_a_pass",
        len(result) == 1 and result[0].status is not CheckStatus.PASS,
    )
    check(
        f"email_backend_{label}_names_the_backend",
        len(result) == 1 and label in result[0].message.lower(),
    )
    check(
        f"email_backend_{label}_hint_names_smtp",
        len(result) == 1 and "smtp" in result[0].hint.lower(),
    )

# DEBUG on: a development backend is exactly what is expected.
for dev_backend in ("console", "memory"):
    skipped = _email_check(DEBUG=True, EMAIL_BACKEND=dev_backend)
    check(
        f"email_backend_{dev_backend}_skipped_when_debug",
        len(skipped) == 1 and skipped[0].status is CheckStatus.SKIP,
    )

# A real backend with a host configured is clean.
clean = _email_check(DEBUG=False, EMAIL_BACKEND="smtp", EMAIL_HOST="mail.example.com")
check(
    "email_backend_smtp_clean",
    len(clean) == 1 and clean[0].status is CheckStatus.PASS,
)

# ...but an SMTP backend with no host is just as undeliverable.
no_host = _email_check(DEBUG=False, EMAIL_BACKEND="smtp", EMAIL_HOST="")
check(
    "email_host_empty_flagged",
    len(no_host) == 1 and no_host[0].status is not CheckStatus.PASS,
)
check(
    "email_host_empty_names_setting",
    len(no_host) == 1 and "EMAIL_HOST" in no_host[0].message,
)
whitespace = _email_check(DEBUG=False, EMAIL_BACKEND="smtp", EMAIL_HOST="   ")
check(
    "email_host_whitespace_only_flagged",
    len(whitespace) == 1 and whitespace[0].status is not CheckStatus.PASS,
)

# The check is reachable through a whole doctor run, not just directly.
with (
    override_setting("DEBUG", False),
    override_setting("EMAIL_BACKEND", "console"),
):
    deploy_run = run_doctor(skip_db=True)
check(
    "email_backend_surfaces_in_a_doctor_run",
    any(
        r.name == "email_backend" and r.status is not CheckStatus.PASS
        for cat in deploy_run.categories
        for r in cat.checks
    ),
)

# ── Security Decorators ────────────────────────────────────────────────────

print("\n=== Security Decorators ===")

from hyperdjango.response import Response
from hyperdjango.shortcuts import (
    never_cache,
    sensitive_post_parameters,
    sensitive_variables,
    vary_on_cookie,
    vary_on_headers,
    xframe_options_deny,
    xframe_options_exempt,
    xframe_options_sameorigin,
)


class FakeRequest:
    method = "GET"


@xframe_options_deny
async def deny_view(request):
    return Response.json({"ok": True})


r = loop.run_until_complete(deny_view(FakeRequest()))
check("xframe_deny", r.headers.get("X-Frame-Options") == "DENY")


@xframe_options_sameorigin
async def sameorigin_view(request):
    return Response.json({"ok": True})


r = loop.run_until_complete(sameorigin_view(FakeRequest()))
check("xframe_sameorigin", r.headers.get("X-Frame-Options") == "SAMEORIGIN")


@xframe_options_exempt
async def exempt_view(request):
    resp = Response.json({"ok": True})
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


r = loop.run_until_complete(exempt_view(FakeRequest()))
check(
    "xframe_exempt",
    "X-Frame-Options" not in r.headers and "x-frame-options" not in r.headers,
)


# ── Sensitive-name decorators ──────────────────────────────────────────────
#
# These are only worth shipping if something reads them, so the assertions are
# behavioural: raise from a decorated handler with debug on, and check what the
# error page does and does not print.

print("\n=== Sensitive-name decorators ===")

from hyperdjango import HyperApp
from hyperdjango.request import Request

_sensitive_app = HyperApp(title="Sensitive Test", debug=True)


@_sensitive_app.post("/named")
@sensitive_post_parameters("password")
async def named_sensitive_view(request):
    await request.form()
    raise RuntimeError("boom")


@_sensitive_app.post("/everything")
@sensitive_post_parameters()
async def all_sensitive_view(request):
    await request.form()
    raise RuntimeError("boom")


@_sensitive_app.post("/plain")
async def undecorated_view(request):
    await request.form()
    raise RuntimeError("boom")


@_sensitive_app.get("/query")
@sensitive_variables("token")
async def sensitive_query_view(request):
    raise RuntimeError("boom")


def _debug_body(path, *, method="POST", query_string=""):
    # `accept: text/html` is what makes this a request for the debug PAGE: the
    # traceback page is rendered for a client that asks for HTML, and the
    # masking under test is a property of that page.
    headers = {"accept": "text/html"}
    if method == "POST":
        headers["content-type"] = "application/x-www-form-urlencoded"
    request = Request(
        method=method,
        path=path,
        query_string=query_string,
        headers=headers,
        body=b"user=alice&password=hunter2" if method == "POST" else b"",
    )
    return loop.run_until_complete(_sensitive_app.handle(request)).body.decode()


_named = _debug_body("/named")
check("sensitive_post: named secret is absent", "hunter2" not in _named)
check("sensitive_post: named param is masked", "********" in _named)
check("sensitive_post: undeclared param still shown", "alice" in _named)

_all = _debug_body("/everything")
check("sensitive_post(): secret absent under no-arg form", "hunter2" not in _all)
check("sensitive_post(): undeclared param also masked", "alice" not in _all)
check("sensitive_post(): mask rendered", _all.count("********") == 2)

_plain = _debug_body("/plain")
check("undecorated handler still echoes POST data", "hunter2" in _plain)
check("undecorated handler applies no mask", "********" not in _plain)

_query = _debug_body("/query", method="GET", query_string="token=s3cr3t&page=2")
check("sensitive_variables: query secret absent", "s3cr3t" not in _query)
check("sensitive_variables: query param masked", "********" in _query)
check("sensitive_variables: undeclared query param shown", "page" in _query)


# The decorators must WRAP: mutating the handler would change behaviour for
# every other reference to the same function object.
async def _shared_handler(request):
    return Response.json({"ok": True})


_decorated_shared = sensitive_post_parameters("password")(_shared_handler)
check(
    "decorator wraps rather than mutating the original",
    _decorated_shared is not _shared_handler,
)
check(
    "original function carries no declaration after decoration",
    not hasattr(_shared_handler, "_sensitive_post_parameters"),
)
check(
    "wrapper keeps the original name",
    _decorated_shared.__name__ == "_shared_handler",
)
check(
    "wrapper still calls through",
    loop.run_until_complete(_decorated_shared(FakeRequest())).status == 200,
)


@never_cache
async def no_cache_view(request):
    return Response.json({"ok": True})


r = loop.run_until_complete(no_cache_view(FakeRequest()))
cc = r.headers.get("Cache-Control", "")
check("never_cache_no_store", "no-store" in cc)
check("never_cache_no_cache", "no-cache" in cc)
check("never_cache_private", "private" in cc)
check("never_cache_expires", r.headers.get("Expires") == "0")


@vary_on_headers("Accept-Language", "Cookie")
async def vary_view(request):
    return Response.json({"ok": True})


r = loop.run_until_complete(vary_view(FakeRequest()))
# merge_vary writes the header in whichever spelling is already there
# (lowercase when none is); the serializer folds names once per response.
vary = r.headers.get("vary", "")
check("vary_headers", "Accept-Language" in vary and "Cookie" in vary)


@vary_on_cookie
async def vary_cookie_view(request):
    return Response.json({"ok": True})


r = loop.run_until_complete(vary_cookie_view(FakeRequest()))
check("vary_cookie", "Cookie" in r.headers.get("vary", ""))

# ── Query Instrumentation ──────────────────────────────────────────────────

print("\n=== Query Instrumentation ===")

from hyperdjango.database import Database

# Built without __init__ on purpose: the wrapper stack has to be there anyway.
db = Database.__new__(Database)

# Test wrapper registration
check("no_wrappers_initially", len(db._execute_wrappers) == 0)


def my_wrapper(execute, sql, params):
    return execute(sql, params)


with db.execute_wrapper(my_wrapper):
    check("wrapper_registered", len(db._execute_wrappers) == 1)
    check("wrapper_is_ours", db._execute_wrappers[0] is my_wrapper)

check("wrapper_removed", len(db._execute_wrappers) == 0)


# Test nested wrappers
def wrapper1(execute, sql, params):
    return execute(sql, params)


def wrapper2(execute, sql, params):
    return execute(sql, params)


with db.execute_wrapper(wrapper1):
    check("nested_1", len(db._execute_wrappers) == 1)
    with db.execute_wrapper(wrapper2):
        check("nested_2", len(db._execute_wrappers) == 2)
    check("nested_back_to_1", len(db._execute_wrappers) == 1)

check("nested_back_to_0", len(db._execute_wrappers) == 0)

# ── Summary ────────────────────────────────────────────────────────────────

print(f"\n{'=' * 60}")
print(f"Checks & decorators tests: {passed} passed, {failed} failed")
if errors:
    print("\nFailures:")
    for e in errors:
        print(e)
print(f"{'=' * 60}")

loop.close()
sys.exit(0 if failed == 0 else 1)
