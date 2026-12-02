"""SessionAuth cookie-attribute resolution.

Regression for a slop bug: the cookie resolver's comment claimed the
constructor params self.cookie_httponly / self.cookie_samesite took priority
over conf settings, but those attributes did not exist — httponly/samesite were
read from settings ONLY, ignoring any per-instance intent. The fix adds real
cookie_httponly / cookie_samesite constructor params (None → defer to setting)
so a per-instance intent is honoured. Whether the cookie is Secure has no
per-instance override: ``SESSION_COOKIE_SECURE`` alone decides it.

The resolver now returns a ``CookiePolicy``: the one value both the write
(``login``) and the clear (``logout``) read, so the cookie cannot be set at one
scope and expired at another.

Run: uv run pytest tests/test_standalone/test_session_cookie_flags.py -q
"""

from unittest.mock import patch

import pytest

from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.testkit import override_setting


def _policy(**ctor):
    return SessionAuth(secret="k", **ctor)._cookie_policy()


def test_defaults_defer_to_settings():
    # No cookie params → httponly/samesite come from conf defaults.
    policy = _policy()
    assert policy.httponly is True  # SESSION_COOKIE_HTTPONLY default
    assert policy.samesite == "Lax"  # SESSION_COOKIE_SAMESITE default


def test_the_policy_names_the_cookie_it_governs():
    # The name travels with the attributes, so a clear cannot address a
    # different cookie than the write.
    auth = SessionAuth(secret="k")
    assert auth._cookie_policy().name == auth.cookie_name


def test_constructor_httponly_overrides_setting():
    # Explicit False must win even though the setting defaults True.
    assert _policy(cookie_httponly=False).httponly is False


def test_constructor_samesite_overrides_setting():
    assert _policy(cookie_samesite="Strict").samesite == "Strict"


def test_none_params_fall_through_to_setting():
    # None (the default) means "use the setting" — proven by flipping the setting.
    with patch("hyperdjango.auth.sessions.get_setting") as gs:
        gs.side_effect = lambda key, *a: {
            "SESSION_EXPIRE_AT_BROWSER_CLOSE": False,
            "SESSION_COOKIE_DOMAIN": "",
            "SESSION_COOKIE_PATH": "/",
            "SESSION_COOKIE_SECURE": False,
            "SESSION_COOKIE_HTTPONLY": False,  # atypical value to prove sourcing
            "SESSION_COOKIE_SAMESITE": "Strict",
            "SESSION_COOKIE_NAME": "sid",
            "SESSION_COOKIE_AGE_SECONDS": 3600,
        }.get(key)
        auth = SessionAuth(secret="k")
        policy = auth._cookie_policy()
    assert policy.httponly is False
    assert policy.samesite == "Strict"


def test_secure_is_the_setting():
    # SESSION_COOKIE_SECURE defaults True, and it is the whole answer: turning
    # it off (a development server on plain HTTP) turns the flag off — which a
    # constructor default of True used to overrule, so the setting did nothing.
    assert _policy().secure is True
    with override_setting("SESSION_COOKIE_SECURE", False):
        assert _policy().secure is False
    with override_setting("SESSION_COOKIE_SECURE", True):
        assert _policy().secure is True


def test_from_settings_follows_the_setting():
    # The application's one way to build SessionAuth reads the same setting.
    # This is exactly the path where the setting used to do nothing.
    with override_setting("SECRET_KEY", "cookie-flags-test-secret-" + "k" * 40):
        with override_setting("SESSION_COOKIE_SECURE", False):
            assert SessionAuth.from_settings()._cookie_policy().secure is False
        with override_setting("SESSION_COOKIE_SECURE", True):
            assert SessionAuth.from_settings()._cookie_policy().secure is True


def test_no_constructor_override_of_secure():
    # A second authority that could contradict the setting is not accepted.
    with pytest.raises(TypeError, match="secure_cookie"):
        SessionAuth(secret="k", secure_cookie=False)
