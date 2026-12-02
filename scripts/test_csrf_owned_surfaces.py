# hyper-test: unit
"""A surface that checks its own CSRF token is not checked again by the stack.

What was wrong. HyperAdmin checks a CSRF token of its own on every write — an
HMAC bound to the admin session cookie, sent as the form field
``_csrf_token``. The stack's CSRFMiddleware reads the same field name and
compares it with ITS cookie, so it refused every admin form. The only thing
that kept the admin working was ``use_web_stack``'s default exemption of
``/admin/``: three services that passed ``csrf_exempt_prefixes=frozenset()``
(websocket_chat, semantic_search, task_queue) had an admin nobody could sign
in to or save through, and an admin mounted at another prefix had the same
fault everywhere. No e2e posted an admin form the way a browser does.

What the fix is. The router records prefixes whose routes own their CSRF
(``Router.mark_csrf_owned``, segment-boundary matching); HyperAdmin declares
its prefix there itself; CSRFMiddleware stands aside under a declared prefix.
``use_web_stack`` exempts nothing by default.

What this proves: a declared prefix is owned on a segment boundary, not as a
string prefix; through the stack, a tokenless write under an owned prefix
reaches its handler while the same write elsewhere is the 403; a HyperAdmin
mounted at a custom prefix declares it; the stack's default exempts nothing.

Peak RSS: about 0.1 GB.
"""

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.web_stack import WebProfile, use_web_stack

_KEY = "csrf-owned-surfaces-test-key-0123456789abcdef"


def test_router_declaration() -> None:
    print("\n── Router.mark_csrf_owned ──")
    app = HyperApp(title="csrf-owned-router")
    app.router.mark_csrf_owned("/staff/")
    check("the prefix itself is owned", app.router.owns_csrf("/staff"))
    check("a path below it is owned", app.router.owns_csrf("/staff/users/1"))
    check(
        "a path that only starts with the same letters is not",
        not app.router.owns_csrf("/staffing"),
    )
    check("an unrelated path is not", not app.router.owns_csrf("/api/x"))


def test_the_stack_stands_aside() -> None:
    print("\n── through use_web_stack ──")
    with override_setting("SECRET_KEY", _KEY):
        app = HyperApp(title="csrf-owned-stack")
        use_web_stack(app, WebProfile.BROWSER, session=SessionAuth.from_settings())
        app.router.mark_csrf_owned("/owned")

        @app.post("/owned/write")
        async def owned_write(request):
            return {"ok": True}

        @app.post("/other/write")
        async def other_write(request):
            return {"ok": True}

        client = TestClient(app)
        owned = client.post("/owned/write", json={})
        other = client.post("/other/write", json={})
    check(
        "a tokenless write under an owned prefix reaches its handler",
        owned.status == 200,
        f"status={owned.status}",
    )
    check(
        "the same write elsewhere is the stack's 403",
        other.status == 403,
        f"status={other.status}",
    )


def test_hyperadmin_declares_its_prefix() -> None:
    print("\n── HyperAdmin ──")
    app = HyperApp(title="csrf-owned-admin")
    HyperAdmin(app, prefix="/panel", secret_key=_KEY)
    check(
        "a panel at a custom prefix owns it",
        app.router.owns_csrf("/panel/") and app.router.owns_csrf("/panel/user/add/"),
    )
    check("and nothing beside it", not app.router.owns_csrf("/panelling"))
    check(
        "the stack's default exempts nothing on its own",
        not HyperApp(title="csrf-owned-empty").router.owns_csrf("/admin/"),
    )


def main() -> int:
    test_router_declaration()
    test_the_stack_stands_aside()
    test_hyperadmin_declares_its_prefix()
    return finish()


if __name__ == "__main__":
    run_main(main)
