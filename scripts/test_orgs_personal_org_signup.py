"""Personal organizations under invite-only signup are refused at install.

# hyper-test: unit

What was wrong
--------------
``OrgPolicy`` refused one contradictory pair — ``personal_org`` with
``MembershipMode.SINGLE`` — and accepted the other. With
``personal_org=True`` and ``SignupMode.INVITE`` the policy was built, the
installer attached the ``post_save`` receiver, and the application started
clean.

Then every single sign-up failed. The receiver calls ``create_org`` with the
brand-new user as the actor; ``create_org``'s invite-only gate refuses an actor
holding neither ``organization.create`` nor staff status, which a user one
instant old does not hold; and ``post_save`` is sent with ``send_robust``, so
the ``OrgAuthorizationError`` was logged with a traceback and swallowed. The
user row existed, the organization did not, no membership was written, and
under the default ``ORG_REQUIRE=True`` every subsequent request from that user
was a 403. The visible symptom — "new users can't do anything" — is three
layers from the cause, and a launch-day signup spike wrote one traceback per
user on the registration hot path.

What this proves
----------------
* ``install_organizations`` refuses the combination, with an ``OrgPolicyError``
  naming BOTH settings and both ways out.
* The refusal is all-or-nothing: the application is left with no organization
  middleware, no startup hook and no readiness check, exactly as it was.
* Each half alone still installs — ``personal_org`` with open signup, and
  invite-only signup without personal organizations — so the refusal is about
  the combination and not about either setting.
* A policy taken from settings is refused the same way, which is the shape a
  deployment actually reaches it through.

Run: uv run hyper-test orgs_personal_org_signup
"""

from unittest.mock import patch

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import DEFAULTS, clear_settings_cache
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.policy import OrgPolicy, OrgPolicyError, SignupMode
from hyperdjango.tenancy import TenantMiddleware
from hyperdjango.testkit import check, finish, run_main

SECRET = "orgs-personal-signup-test-secret-0123456789"

# Never connected: installation is import-time wiring and the refusal under
# test happens before anything reaches the database. The URL exists only
# because HyperApp.db refuses to hand out a handle without one.
DB_URL = "postgresql://localhost:5432/hyperdjango_test"


def _app(title: str) -> HyperApp:
    app = HyperApp(title=title, database=DB_URL)
    app.use(SessionAuth(secret=SECRET))
    return app


def _raises(fn) -> BaseException | None:
    try:
        fn()
    except BaseException as exc:  # noqa: BLE001 — the refusal IS the assertion
        return exc
    return None


def _middleware_names(app: HyperApp) -> list[str]:
    return [type(mw).__name__ for mw in app._middleware._middleware]


def test_combination_is_refused() -> None:
    app = _app("orgs-personal-invite")
    policy = OrgPolicy(personal_org=True, signup=SignupMode.INVITE, require_org=False)
    refusal = _raises(lambda: install_organizations(app, policy=policy))

    check(
        "installing personal_org with invite-only signup is refused",
        isinstance(refusal, OrgPolicyError),
        f"got {type(refusal).__name__ if refusal else 'no exception'}",
    )
    message = str(refusal)
    check(
        "the refusal names the personal-organization setting",
        "ORG_PERSONAL" in message or "personal_org" in message,
        message,
    )
    check(
        "the refusal names the signup setting",
        "ORG_SIGNUP" in message or "SignupMode" in message,
        message,
    )
    check(
        "the refusal says what would actually happen to a new user",
        "no organization" in message,
        message,
    )
    check(
        "the refusal leaves no organization middleware behind",
        not any(isinstance(mw, TenantMiddleware) for mw in app._middleware._middleware),
        str(_middleware_names(app)),
    )
    check(
        "the refusal registers no readiness check",
        "organizations" not in app._health_checks,
        str(sorted(app._health_checks)),
    )
    check(
        "the refusal registers no startup hook",
        app._on_startup == [],
        str(app._on_startup),
    )
    check(
        "the refusal leaves the application uninstalled, so a corrected "
        "policy can still install",
        uninstall_organizations(app) is False,
    )


def test_personal_org_with_open_signup_installs() -> None:
    app = _app("orgs-personal-open")
    policy = OrgPolicy(personal_org=True, signup=SignupMode.OPEN, require_org=False)
    refusal = _raises(lambda: install_organizations(app, policy=policy))
    check(
        "personal organizations with open signup install",
        refusal is None,
        str(refusal),
    )
    check(
        "the tenant middleware is installed",
        any(isinstance(mw, TenantMiddleware) for mw in app._middleware._middleware),
        str(_middleware_names(app)),
    )
    uninstall_organizations(app)


def test_invite_signup_without_personal_orgs_installs() -> None:
    app = _app("orgs-invite-only")
    policy = OrgPolicy(personal_org=False, signup=SignupMode.INVITE, require_org=False)
    refusal = _raises(lambda: install_organizations(app, policy=policy))
    check(
        "invite-only signup without personal organizations installs",
        refusal is None,
        str(refusal),
    )
    uninstall_organizations(app)


def test_settings_reach_the_same_refusal() -> None:
    """The shape a deployment reaches it through: two environment values."""
    app = _app("orgs-personal-invite-settings")
    with patch.dict(
        DEFAULTS,
        {"ORG_PERSONAL": True, "ORG_SIGNUP": "invite", "ORG_REQUIRE": False},
        clear=False,
    ):
        clear_settings_cache()
        refusal = _raises(lambda: install_organizations(app))
    clear_settings_cache()
    check(
        "ORG_PERSONAL=1 with ORG_SIGNUP=invite is refused from settings too",
        isinstance(refusal, OrgPolicyError),
        f"got {type(refusal).__name__ if refusal else 'no exception'}: {refusal}",
    )


def main() -> bool:
    print("\n── the contradictory combination ──")
    test_combination_is_refused()
    print("\n── each half alone still installs ──")
    test_personal_org_with_open_signup_installs()
    test_invite_signup_without_personal_orgs_installs()
    print("\n── and settings reach the same refusal ──")
    test_settings_reach_the_same_refusal()
    return finish()


if __name__ == "__main__":
    run_main(main)
