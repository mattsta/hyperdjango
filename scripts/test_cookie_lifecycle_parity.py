#!/usr/bin/env python3
"""A cookie is cleared at exactly the scope it was written to.

What was wrong. ``SessionAuth`` resolved the session cookie's attributes in
``_cookie_kwargs()`` — Domain, Path, Secure, SameSite, HttpOnly, all read from
the ``SESSION_COOKIE_*`` settings — and handed them to ``set_cookie`` on every
write, while ``logout()`` and ``logout_async()`` called
``response.delete_cookie(self.cookie_name)`` with no arguments at all. The
clearing cookie therefore carried ``delete_cookie``'s own defaults: ``Path=/``,
no ``Domain``, no ``Secure``, ``SameSite=Lax``. Under the default configuration
those happen to coincide with the write, which is why nothing caught it; under
the deployment ``docs/settings.md`` documents — ``SESSION_COOKIE_DOMAIN`` set
to a parent domain so sessions are shared across subdomains — they do not
coincide on a single attribute.

Why it mattered. RFC 6265 §4.1.2 identifies a stored cookie by
(name, Domain, Path), and a user agent replaces a stored cookie only when all
three match. A clearing Set-Cookie at a different Domain or Path does not
remove anything: the browser stores a SECOND, empty cookie beside the original
and keeps sending the original on every subsequent request. "Log out" left the
session credential on the device. Dropping ``Secure`` compounds it — under
Strict Secure Cookies a non-Secure write over a plain-HTTP hop cannot overwrite
a Secure cookie at all — and a path under the configured ``Path`` then carries
two same-named cookies whose order decides what the server reads.

What this proves. Under ``SESSION_COOKIE_DOMAIN``/``_PATH``/``_SECURE``/
``_SAMESITE`` all moved off their defaults, the ``Set-Cookie`` that logout
writes carries the same Path, Domain, Secure, SameSite and HttpOnly as the one
login wrote, plus ``Max-Age=0`` — asserted on the parsed attributes, not on
substrings — on the sync and the async path alike. A ``http.cookiejar`` jar
(the browser's own storage model, not ours) fed the real login response and
then the real logout response holds no session cookie afterwards. The same
parity holds for the OAuth2 PKCE cookie and the CSRF token cookie, and no
module under ``hyperdjango/`` writes or clears a cookie outside a
``CookiePolicy`` any more, so a new cookie cannot reintroduce the divergence.

Restoring ``response.delete_cookie(self.cookie_name)`` in either logout fails
the attribute-parity checks and leaves the session cookie in the jar.

Peak RSS: 69 MB (run JSON ``peak_rss_mb``). No server, no database.

# hyper-test: unit

Usage:
    uv run hyper-test cookie_lifecycle_parity
"""

import asyncio
import http.cookiejar
import inspect
import pathlib
import sys
import urllib.request
from dataclasses import dataclass, field
from email.message import Message

from hyperdjango.app import HyperApp
from hyperdjango.auth.oauth2 import _pkce_cookie_policy
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.response import CookiePolicy, Response
from hyperdjango.standalone_middleware import CSRFMiddleware
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, override_setting, run_main

# The shared source reader lives beside this file; the runner invokes scripts
# from the repository root, where that directory is not on the import path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from _treescan import read_source  # noqa: E402

SECRET = "cookie-lifecycle-parity-detector-secret-0123456789"
CSRF_SECRET = "cookie-lifecycle-parity-csrf-secret-0123456789"
_ROOT = pathlib.Path(__file__).resolve().parent.parent

# The documented multi-subdomain deployment: every session cookie setting moved
# off its default, which is the only configuration in which a mismatched clear
# is observable.
COOKIE_DOMAIN = ".example.com"
COOKIE_PATH = "/app"
COOKIE_SAMESITE = "Strict"
ORIGIN = "https://app.example.com"

# The attributes that decide whether a clearing cookie addresses the stored one.
IDENTITY_ATTRS = ("path", "domain", "samesite", "secure", "httponly")


@dataclass(slots=True)
class CookieAttrs:
    """One parsed ``Set-Cookie`` line.

    Attribute-valued entries (Path, Domain, SameSite, Max-Age) land in
    ``values``; valueless flags (Secure, HttpOnly) land in ``flags``. Parsing
    once and comparing the parse — rather than testing one string for a
    substring of another — is what makes ``SameSite=Lax`` and
    ``SameSite=Lax; Secure`` distinguishable.
    """

    name: str
    value: str
    values: dict[str, str] = field(default_factory=dict)
    flags: frozenset[str] = frozenset()

    def attr(self, key: str) -> str | None:
        """The attribute's value, ``""`` for a bare flag, ``None`` when absent."""
        if key in self.values:
            return self.values[key]
        if key in self.flags:
            return ""
        return None


def parse_cookie(line: str) -> CookieAttrs:
    """Parse a ``Set-Cookie`` header value into its name, value and attributes."""
    parts = [p.strip() for p in line.split(";")]
    name, _, value = parts[0].partition("=")
    values: dict[str, str] = {}
    flags: set[str] = set()
    for part in parts[1:]:
        if not part:
            continue
        key, sep, val = part.partition("=")
        if sep:
            values[key.strip().lower()] = val.strip()
        else:
            flags.add(key.strip().lower())
    return CookieAttrs(
        name=name.strip(), value=value, values=values, flags=frozenset(flags)
    )


@dataclass(slots=True)
class JarResponse:
    """The minimum of the urllib response interface ``CookieJar`` reads.

    ``http.cookiejar`` is the browser storage model written down: it applies
    the RFC 6265 (name, Domain, Path) replacement rule itself, so feeding it
    our two real Set-Cookie lines answers "does the browser still hold the
    session cookie" without us re-implementing the rule we are testing.
    """

    lines: list[str]

    def info(self) -> Message:
        message = Message()
        for line in self.lines:
            message["Set-Cookie"] = line
        return message


@dataclass(slots=True)
class SessionIdBox:
    """Carries the id login minted over to the logout handler."""

    session_id: str = ""


def cookie_lines(headers: dict[str, str]) -> list[str]:
    """Split the response's Set-Cookie mirror into one line per cookie."""
    raw = headers.get("set-cookie", "")
    if not raw:
        return []
    return raw.split("\r\nset-cookie: ")


def named(lines: list[str], name: str) -> CookieAttrs | None:
    """The parsed cookie called ``name``, or None when the response set none."""
    for line in lines:
        parsed = parse_cookie(line)
        if parsed.name == name:
            return parsed
    return None


def check_pair(label: str, written: CookieAttrs, cleared: CookieAttrs) -> None:
    """Every identity-bearing attribute of the clear equals the write's."""
    check(
        f"{label}: the clear names the same cookie",
        cleared.name == written.name,
        f"{written.name!r} vs {cleared.name!r}",
    )
    for key in IDENTITY_ATTRS:
        check(
            f"{label}: {key} matches the write",
            cleared.attr(key) == written.attr(key),
            f"set {written.attr(key)!r}, clear {cleared.attr(key)!r}",
        )
    check(
        f"{label}: the clear expires the cookie",
        cleared.values.get("max-age") == "0",
        repr(cleared.values.get("max-age")),
    )
    check(
        f"{label}: the clear carries no value",
        cleared.value == "",
        repr(cleared.value),
    )


def session_settings():
    """The documented multi-subdomain configuration, as one context."""
    return (
        override_setting("SESSION_COOKIE_DOMAIN", COOKIE_DOMAIN),
        override_setting("SESSION_COOKIE_PATH", COOKIE_PATH),
        override_setting("SESSION_COOKIE_SECURE", True),
        override_setting("SESSION_COOKIE_SAMESITE", COOKIE_SAMESITE),
        override_setting("SESSION_COOKIE_HTTPONLY", True),
    )


def build_session_app(auth: SessionAuth, box: SessionIdBox) -> HyperApp:
    """A two-route app whose only job is to log in and log out."""
    app = HyperApp()

    @app.post("/login")
    async def login(request):
        response = Response.json({"ok": True})
        box.session_id = auth.login(response, {"id": 7, "username": "parity"}, request)
        return response

    @app.post("/logout")
    async def logout(request):
        response = Response.json({"ok": True})
        auth.logout(response, box.session_id, request)
        return response

    return app


def check_session_cookie_round_trip() -> None:
    """Login and logout, over the wire, under the documented deployment."""
    domain_ctx, path_ctx, secure_ctx, samesite_ctx, httponly_ctx = session_settings()
    with domain_ctx, path_ctx, secure_ctx, samesite_ctx, httponly_ctx:
        auth = SessionAuth(secret=SECRET)
        box = SessionIdBox()
        client = TestClient(build_session_app(auth, box))

        login_lines = cookie_lines(client.post("/login").headers)
        logout_lines = cookie_lines(client.post("/logout").headers)

    written = named(login_lines, auth.cookie_name)
    cleared = named(logout_lines, auth.cookie_name)
    if not check(
        "session: login writes the session cookie",
        written is not None,
        str(login_lines),
    ):
        return
    if not check(
        "session: logout writes a clearing cookie",
        cleared is not None,
        str(logout_lines),
    ):
        return

    # The settings really were in force — otherwise the parity below would be
    # the trivially-true comparison of two default cookies.
    check(
        "session: the written cookie carries the configured Domain",
        written.attr("domain") == COOKIE_DOMAIN,
        repr(written.attr("domain")),
    )
    check(
        "session: the written cookie carries the configured Path",
        written.attr("path") == COOKIE_PATH,
        repr(written.attr("path")),
    )
    check(
        "session: the written cookie carries the configured SameSite",
        written.attr("samesite") == COOKIE_SAMESITE,
        repr(written.attr("samesite")),
    )
    check("session: the written cookie is Secure", "secure" in written.flags)
    check("session: the written cookie is HttpOnly", "httponly" in written.flags)

    check_pair("session sync", written, cleared)
    check_browser_jar(login_lines, logout_lines, auth.cookie_name)


def check_browser_jar(
    login_lines: list[str], logout_lines: list[str], cookie_name: str
) -> None:
    """The browser's own storage model: is the credential gone afterwards?"""
    jar = http.cookiejar.CookieJar()
    login_request = urllib.request.Request(f"{ORIGIN}{COOKIE_PATH}/login")
    jar.extract_cookies(JarResponse(lines=login_lines), login_request)
    stored = [c for c in jar if c.name == cookie_name]
    if not check(
        "browser: the jar accepts the session cookie on login",
        len(stored) == 1 and bool(stored[0].value),
        f"{len(stored)} cookie(s) named {cookie_name!r}",
    ):
        return

    logout_request = urllib.request.Request(f"{ORIGIN}{COOKIE_PATH}/logout")
    jar.extract_cookies(JarResponse(lines=logout_lines), logout_request)
    jar.clear_expired_cookies()
    remaining = [c for c in jar if c.name == cookie_name]
    check(
        "browser: no session cookie survives logout",
        remaining == [],
        "; ".join(
            f"{c.name}={c.value!r} domain={c.domain} path={c.path}" for c in remaining
        ),
    )


def check_session_cookie_async_path() -> None:
    """``login_async``/``logout_async`` agree with each other too."""

    async def drive() -> tuple[list[str], list[str]]:
        auth = SessionAuth(secret=SECRET)
        login_response = Response.empty()
        session_id = await auth.login_async(
            login_response, {"id": 8, "username": "parity-async"}
        )
        logout_response = Response.empty()
        await auth.logout_async(logout_response, session_id)
        return login_response._cookie_lines(), logout_response._cookie_lines()

    domain_ctx, path_ctx, secure_ctx, samesite_ctx, httponly_ctx = session_settings()
    with domain_ctx, path_ctx, secure_ctx, samesite_ctx, httponly_ctx:
        login_lines, logout_lines = asyncio.run(drive())

    written = named(login_lines, "sessionid")
    cleared = named(logout_lines, "sessionid")
    if not check(
        "session async: both legs wrote a cookie",
        written is not None and cleared is not None,
        f"{login_lines} / {logout_lines}",
    ):
        return
    check_pair("session async", written, cleared)


def check_pkce_cookie_pair() -> None:
    """The OAuth2 verifier cookie's write and clear read one policy."""
    for secure in (True, False):
        policy = _pkce_cookie_policy(secure)
        set_response = Response.empty()
        policy.apply(set_response, "verifier-value")
        clear_response = Response.empty()
        policy.clear(clear_response)
        written = named(set_response._cookie_lines(), policy.name)
        cleared = named(clear_response._cookie_lines(), policy.name)
        if not check(
            f"pkce(secure={secure}): both legs wrote a cookie",
            written is not None and cleared is not None,
        ):
            continue
        check(
            f"pkce(secure={secure}): the write follows the scheme",
            ("secure" in written.flags) is secure,
            str(written.flags),
        )
        check_pair(f"pkce(secure={secure})", written, cleared)


def check_csrf_cookie_pair() -> None:
    """The CSRF token cookie carries its settings, and clears at that scope."""
    with (
        override_setting("CSRF_COOKIE_DOMAIN", COOKIE_DOMAIN),
        override_setting("CSRF_COOKIE_PATH", COOKIE_PATH),
        override_setting("CSRF_COOKIE_SECURE", True),
        override_setting("CSRF_COOKIE_SAMESITE", COOKIE_SAMESITE),
        override_setting("CSRF_COOKIE_HTTPONLY", True),
    ):
        middleware = CSRFMiddleware(secret=CSRF_SECRET)
        app = HyperApp()

        @app.get("/")
        async def index(request):
            return Response.json({"ok": True})

        app.use(middleware)
        set_lines = cookie_lines(TestClient(app).get("/").headers)
        clear_response = Response.empty()
        middleware._cookie_policy.clear(clear_response)
        clear_lines = clear_response._cookie_lines()

    written = named(set_lines, middleware._cookie_name)
    cleared = named(clear_lines, middleware._cookie_name)
    if not check(
        "csrf: the middleware mints a token cookie",
        written is not None and cleared is not None,
        str(set_lines),
    ):
        return
    check(
        "csrf: the minted cookie carries the configured Domain",
        written.attr("domain") == COOKIE_DOMAIN,
        repr(written.attr("domain")),
    )
    check(
        "csrf: the minted cookie carries the configured Path",
        written.attr("path") == COOKIE_PATH,
        repr(written.attr("path")),
    )
    check_pair("csrf", written, cleared)


def check_delete_takes_the_same_attributes() -> None:
    """``delete_cookie`` can express everything ``set_cookie`` can."""
    set_params = set(inspect.signature(Response.set_cookie).parameters)
    delete_params = set(inspect.signature(Response.delete_cookie).parameters)
    missing = (set_params - {"value", "max_age"}) - delete_params
    check(
        "response: delete_cookie accepts every attribute set_cookie does",
        missing == set(),
        f"missing {sorted(missing)}",
    )

    # A policy with every attribute at a non-default value: the clear must
    # reproduce all of them.
    policy = CookiePolicy(
        name="generic",
        max_age=600,
        path="/deep/path",
        domain=".example.org",
        httponly=False,
        secure=True,
        samesite="None",
    )
    set_response = Response.empty()
    policy.apply(set_response, "v")
    clear_response = Response.empty()
    policy.clear(clear_response)
    written = named(set_response._cookie_lines(), "generic")
    cleared = named(clear_response._cookie_lines(), "generic")
    if not check(
        "policy: both legs wrote a cookie",
        written is not None and cleared is not None,
    ):
        return
    check_pair("policy", written, cleared)


def check_every_cookie_goes_through_a_policy() -> None:
    """No module writes or clears a cookie outside ``CookiePolicy``.

    The divergence this file exists for is only possible where a call site
    spells the attributes itself. ``response.py`` owns the two primitives; every
    other module states its cookie once, as a policy, and uses ``apply`` and
    ``clear``.
    """
    offenders: list[str] = []
    for path in sorted((_ROOT / "hyperdjango").rglob("*.py")):
        if path.name == "response.py" and path.parent.name == "hyperdjango":
            continue
        source = read_source(path)
        if source is None:
            continue
        for number, line in enumerate(source.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if ".set_cookie(" in stripped or ".delete_cookie(" in stripped:
                offenders.append(f"{path.relative_to(_ROOT)}:{number}: {stripped}")
    check(
        "platform: every cookie is written through a CookiePolicy",
        offenders == [],
        " | ".join(offenders),
    )


def main() -> bool:
    check_session_cookie_round_trip()
    check_session_cookie_async_path()
    check_pkce_cookie_pair()
    check_csrf_cookie_pair()
    check_delete_takes_the_same_attributes()
    check_every_cookie_goes_through_a_policy()
    return finish()


if __name__ == "__main__":
    run_main(main)
