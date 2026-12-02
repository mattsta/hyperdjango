"""One way to sign in, sign out, register and change a password.

Every bundled service with accounts used to write the same five handlers —
register, login, logout, password change, and the page that posts to them —
out of the same five or six platform calls, each in its own way. What varied was
what each one forgot: one had no brute-force lockout at all, most used the
in-process lockout's synchronous verbs (so several server processes each
allowed their own set of guesses), one checked the lockout AFTER verifying the
password (so N racing guesses all passed a check none had counted), one looked
an account up by email and answered an unknown address without verifying
anything (the time the refusal took said whether the address had an account),
only one wrote ``LOGIN_FAILED`` to the security log, and three still carried a
password length rule of their own beside the configured policy.

This module is the sign-in path those handlers now call:

:func:`sign_in`
    Counts the attempt against the configured lockout BEFORE any credential is
    checked (``SessionAuth.aadmit_login_attempt`` — the shared lockout when the
    application installed ``DatabaseLoginLockout``), verifies the credentials
    through ``PermissionChecker.verify_credentials`` (exactly one password
    verification on every path, an unknown or inactive account included),
    records ``LOGIN_FAILED`` / ``RATE_LIMIT_HIT`` / ``LOGIN_SUCCESS``, and
    issues a session through the ``SessionAuth`` (the id presented in the
    request's cookie is rotated out). It returns a typed
    :class:`SignInResult`; the caller decides the response and hands it to
    :meth:`SignInResult.apply`, which sets the cookie.
:func:`sign_out`
    Ends the request's session; :meth:`SignedOut.apply` expires the cookie.
:func:`register`
    ``PermissionChecker.create_user`` (the configured password policy is the
    only password rule; a refusal is the unified 400 naming
    ``errors.password``), a 409 for a taken name decided by the UNIQUE
    constraint as well as the pre-check, an ``on_created`` hook inside the same
    transaction (grant a role, create a profile), then signed in.
:func:`change_own_password`
    ``hyperdjango.auth.change_password(current_password=)``: the current
    password proved under the same lockout, then every other session of the
    account ends after COMMIT and this one is re-issued.
:func:`mount_account_routes`
    Registers all of the above as routes — JSON, and HTML form pages (with an
    htmx redirect) rendered from the service's own ``auth/*.html`` templates
    when it has them, the platform's defaults when it does not.

Everything here signs in the platform's accounts (``hyper_users``), the one
account source a session is resolved in; an application's own account data is
a profile keyed by the platform user (:mod:`hyperdjango.auth.profiles`).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from hyperdjango.app import HyperApp
from hyperdjango.auth.account_templates import (
    DEFAULT_LOGIN_TEMPLATE,
    DEFAULT_PASSWORD_TEMPLATE,
    DEFAULT_REGISTER_TEMPLATE,
)
from hyperdjango.auth.password_change import (
    CurrentPasswordIncorrect,
    KeptSession,
    PasswordAttemptsBlocked,
    change_password,
)
from hyperdjango.auth.permissions import LoginField, PermissionChecker
from hyperdjango.auth.sessions import (
    SESSION_ID_KEY,
    IssuedSession,
    SessionAuth,
    build_session_data,
    is_safe_redirect_url,
)
from hyperdjango.auth.user import User, normalize_username
from hyperdjango.auth.validators import PasswordValidationError
from hyperdjango.body import is_form_content_type, read_body
from hyperdjango.context_processors import TemplateContext
from hyperdjango.database import Database, get_db
from hyperdjango.db.pgzig_connection import IntegrityError, is_unique_violation
from hyperdjango.emailaddr import is_valid_email
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import HTTPException
from hyperdjango.extensions import require_async_callable, require_sync_callable
from hyperdjango.messages import success as flash_success
from hyperdjango.ratelimit_client import RETRY_AFTER, retry_after_value
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import SecurityEvent, arecord_auth_event
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.validator import (
    ValidationError,
    ValidationErrors,
    errors_by_field,
)


class SignInOutcome(StrEnum):
    """How a sign-in attempt ended."""

    #: Signed in; the result carries the account and its new session.
    OK = "ok"
    #: The credentials name no active account. Deliberately one outcome for an
    #: unknown name, a wrong password and an inactive account.
    INVALID = "invalid"
    #: The address is locked out; nothing was verified.
    LOCKED = "locked"


class PasswordChangeOutcome(StrEnum):
    """How a signed-in account's own password change ended."""

    CHANGED = "changed"
    #: The current password did not verify.
    WRONG_CURRENT = "wrong_current"
    #: The address is locked out; nothing was verified.
    LOCKED = "locked"
    #: The stored hash moved between reading it and writing (a concurrent
    #: change or reset): nothing was written.
    CONFLICT = "conflict"


_INVALID_DETAIL = "Invalid credentials"
_LOCKED_DETAIL = "Too many sign-in attempts — try again later"


@dataclass(frozen=True, slots=True)
class SignInResult:
    """What :func:`sign_in` or :func:`register` decided.

    ``user`` and ``session`` are set only on ``OK`` (``session`` is None for a
    registration asked not to sign in). ``retry_after`` is the lockout window,
    in seconds, on ``LOCKED``.
    """

    outcome: SignInOutcome
    auth: SessionAuth
    user: User | None = None
    session: IssuedSession | None = None
    retry_after: int | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is SignInOutcome.OK

    def apply(self, response: Response) -> Response:
        """Set the new session's cookie on ``response`` and return it.

        Raises when there is no session to set — a refused attempt has none,
        and answering it with a response built for a success is the bug.
        """
        if self.session is None:
            raise ValueError(
                f"SignInResult.apply(): this result ({self.outcome}) issued no "
                f"session; answer it with refusal()"
            )
        self.auth.set_session_cookie(response, self.session)
        return response

    def status(self) -> int:
        """The HTTP status of a refusal: 401 for INVALID, 429 for LOCKED."""
        if self.outcome is SignInOutcome.LOCKED:
            return 429
        if self.outcome is SignInOutcome.INVALID:
            return 401
        raise ValueError("SignInResult.status(): the attempt succeeded")

    def detail(self) -> str:
        return (
            _LOCKED_DETAIL if self.outcome is SignInOutcome.LOCKED else _INVALID_DETAIL
        )

    def headers(self) -> dict[str, str]:
        if self.retry_after is None:
            return {}
        return {RETRY_AFTER: retry_after_value(self.retry_after)}

    def refusal(self) -> Response:
        """The unified error response for a refused attempt."""
        return Response.error(self.status(), self.detail(), headers=self.headers())

    def refuse(self) -> NoReturn:
        """Raise the refusal as an ``HTTPException``."""
        raise HTTPException(self.status(), self.detail(), headers=self.headers())


@dataclass(frozen=True, slots=True)
class SignedOut:
    """What :func:`sign_out` did: whether a session was ended."""

    auth: SessionAuth
    ended: bool

    def apply(self, response: Response) -> Response:
        """Expire the session cookie on ``response`` and return it."""
        self.auth.clear_session_cookie(response)
        return response


def _client_key(request: Request) -> str:
    """The lockout key: the resolved client address (TRUSTED_PROXIES-aware)."""
    return request.client_ip or "unknown"


type SessionData = dict[str, object]
#: Builds the session a verified account signs in with, or None when the
#: account may not sign in HERE (see :func:`sign_in`'s ``session``).
type SessionBuilder = Callable[[User, Database], Awaitable[SessionData | None]]


async def sign_in(
    request: Request,
    login: str,
    password: str,
    *,
    auth: SessionAuth,
    by: LoginField = LoginField.USERNAME,
    db: Database | None = None,
    session: SessionBuilder | None = None,
) -> SignInResult:
    """Sign ``login`` in with ``password``; see the module docstring.

    Nothing is written to a response: on ``OK`` call ``result.apply(response)``
    on the response you answer with, otherwise ``result.refusal()`` (or
    ``result.refuse()``).

    ``session(user, db)`` builds the session for an account whose credentials
    verified, for a sign-in that is INTO something — an organization the form
    named, with a role the portal requires — instead of the default
    ``build_session_data(user.id, db, username=...)``. It returns None when the
    account may not sign in there, and that attempt is refused exactly as a
    wrong password is: the same ``INVALID`` outcome and message, counted
    against the lockout and recorded as a failed sign-in, so a form cannot be
    used to learn which accounts belong where. The session it returns must be
    the verified account's.
    """
    require_async_callable(session, owner="sign_in", param="session")
    key = _client_key(request)
    # Counted before the credentials are checked: N guesses racing a slow
    # password verification cannot all pass a check none of them has counted.
    if not await auth.aadmit_login_attempt(key):
        await arecord_auth_event(
            SecurityEvent.RATE_LIMIT_HIT, request, ip=key, detail="sign-in lockout"
        )
        return SignInResult(
            SignInOutcome.LOCKED, auth, retry_after=auth.login_lockout_seconds
        )
    db = db if db is not None else get_db()
    user = await PermissionChecker(db).verify_credentials(login, password, by=by)
    if user is None:
        # The detail names what failed, never the name that was tried: a
        # password typed into the name field would otherwise be logged.
        await auth.arecord_failed_login(
            key, request=request, counted=True, detail="credentials did not verify"
        )
        return SignInResult(SignInOutcome.INVALID, auth)
    data = (
        await build_session_data(user.id, db, username=user.username)
        if session is None
        else await session(user, db)
    )
    if data is None:
        await auth.arecord_failed_login(
            key, request=request, counted=True, detail="account may not sign in here"
        )
        return SignInResult(SignInOutcome.INVALID, auth)
    if data.get(SESSION_ID_KEY) != user.id:
        raise ValueError(
            f"sign_in(session=...) built a session for account "
            f"{data.get(SESSION_ID_KEY)!r}; the credentials verified account "
            f"{user.id!r}"
        )
    await auth.aclear_login_attempts(key)
    issued = await auth.issue_session(data, request)
    return SignInResult(SignInOutcome.OK, auth, user=user, session=issued)


async def _issue(
    request: Request, user: User, auth: SessionAuth, db: Database
) -> IssuedSession:
    session = await build_session_data(user.id, db, username=user.username)
    return await auth.issue_session(session, request)


async def sign_out(request: Request, *, auth: SessionAuth) -> SignedOut:
    """End the request's session (when it has one); apply the result to the
    response to expire the cookie."""
    session_id = request.session_id
    if session_id is None:
        return SignedOut(auth, ended=False)
    await auth.end_session(session_id, request)
    return SignedOut(auth, ended=True)


type OnCreated = Callable[[User, Database], Awaitable[None]]


async def register(
    request: Request,
    username: str,
    password: str,
    *,
    auth: SessionAuth,
    email: str = "",
    sign_in: bool = True,
    on_created: OnCreated | None = None,
    session: SessionBuilder | None = None,
    db: Database | None = None,
) -> SignInResult:
    """Create a platform account and (by default) sign it in.

    The configured password policy is the only password rule: a refused
    password raises ``PasswordValidationError`` (the unified 400 with
    ``errors.password``) and nothing is written. A name already taken is an
    ``HTTPException(409)`` whether the pre-check or the UNIQUE constraint
    decided it. ``on_created(user, tx)`` runs inside the account's
    transaction, so an account without the role or profile it grants never
    exists — and that includes joining an organization: pass ``tx`` as
    ``OrgService.add_member(..., within=tx)`` and a refused join rolls the
    account back with it.

    ``session(user, db)`` builds the session for a registration that signs in
    INTO something — the organization ``on_created`` joined, as the role it
    granted — exactly as ``sign_in(session=...)`` does, and it runs after the
    commit, so it reads the membership. The account was created from this
    password a moment ago, so it is signed in without verifying the password
    again: calling ``sign_in`` after ``register(sign_in=False)`` to get a
    scoped session paid a second password verification for nothing. A builder
    that returns None for the account it was just handed, or a session naming
    another account, is a programming error and raises.
    """
    require_async_callable(on_created, owner="register", param="on_created")
    require_async_callable(session, owner="register", param="session")
    db = db if db is not None else get_db()
    if (
        await User.objects.using(db)
        .filter(username=normalize_username(username))
        .exists()
    ):
        raise HTTPException(409, "Username already taken")
    try:
        async with db.transaction() as tx:
            user = await PermissionChecker(tx).create_user(
                username, password, email=email
            )
            if on_created is not None:
                await on_created(user, tx)
    except IntegrityError as exc:
        # The UNIQUE constraint decides a registration that raced the check.
        if not is_unique_violation(exc):
            raise
        raise HTTPException(409, "Username already taken") from exc
    if not sign_in:
        return SignInResult(SignInOutcome.OK, auth, user=user)
    if session is None:
        issued = await _issue(request, user, auth, db)
        return SignInResult(SignInOutcome.OK, auth, user=user, session=issued)
    data = await session(user, db)
    if data is None:
        raise ValueError(
            f"register(session=...) built no session for account {user.id!r}, "
            f"which it had just created"
        )
    if data.get(SESSION_ID_KEY) != user.id:
        raise ValueError(
            f"register(session=...) built a session for account "
            f"{data.get(SESSION_ID_KEY)!r}; it created account {user.id!r}"
        )
    issued = await auth.issue_session(data, request)
    return SignInResult(SignInOutcome.OK, auth, user=user, session=issued)


async def change_own_password(
    request: Request,
    response: Response,
    current_password: str,
    new_password: str,
    *,
    auth: SessionAuth,
    db: Database | None = None,
) -> PasswordChangeOutcome:
    """Change the signed-in account's own password.

    ``change_password(..., current_password=, keep_session=)`` is the verb:
    it proves the current password in constant time under the sign-in lockout
    (a stolen session is not a free password oracle), judges the new one by
    the policy (``PasswordValidationError``, the unified 400), writes it only
    over the hash it verified, ends every other session of the account after
    COMMIT and re-issues this one under a new id on ``response``. Its two
    refusals of the proof are answered here as outcomes.
    """
    user_id = auth.session_user_id(request)
    if user_id is None:
        raise HTTPException(401, "Authentication required")
    db = db if db is not None else get_db()
    user = await User.objects.using(db).filter(id=user_id).first()
    if user is None:
        raise HTTPException(401, "Authentication required")
    try:
        changed = await change_password(
            user,
            new_password,
            current_password=current_password,
            keep_session=KeptSession(auth, request, response),
            db=db,
        )
    except PasswordAttemptsBlocked:
        return PasswordChangeOutcome.LOCKED
    except CurrentPasswordIncorrect:
        return PasswordChangeOutcome.WRONG_CURRENT
    return PasswordChangeOutcome.CHANGED if changed else PasswordChangeOutcome.CONFLICT


# ── Request bodies ──────────────────────────────────────────────────────────
#
# Presence rules only. The password policy is the configured validators, run
# by create_user / change_password; a length rule here would be a second one.


class SignInBody(BaseModel):
    username: str = VField(min_length=1, max_length=254, strip_whitespace=True)
    password: str = VField(min_length=1)


class EmailSignInBody(BaseModel):
    email: str = VField(min_length=1, max_length=254, strip_whitespace=True)
    password: str = VField(min_length=1)


class RegisterBody(BaseModel):
    """A registration. Subclass it to take more fields; the subclass instance
    is what ``on_register`` receives."""

    username: str = VField(min_length=1, max_length=150, strip_whitespace=True)
    password: str = VField(min_length=1)
    email: str = VField(default="", max_length=254, strip_whitespace=True)


class PasswordChangeBody(BaseModel):
    current_password: str = VField(min_length=1)
    new_password: str = VField(min_length=1)


type OnRegister = Callable[[User, Database, RegisterBody], Awaitable[None]]
type Destination = Callable[[Request], str]


@dataclass(frozen=True, slots=True)
class AccountTemplates:
    """The template names the account pages render.

    A service that has a file at one of these paths in its templates
    directory renders it (it may ``{% extends %}`` its own base); otherwise
    the platform's default page is rendered. Every page gets the context
    processors' names (``csrf_token``, ``csrf_field``, ``user``, …) plus
    ``form`` (the submitted values, password fields never echoed),
    ``errors`` (field → messages), ``error`` (one message), ``next`` and
    ``urls`` (the :class:`AccountRoutes`).
    """

    login: str = "auth/login.html"
    register: str = "auth/register.html"
    password: str = "auth/password.html"


@dataclass(frozen=True, slots=True)
class AccountRoutes:
    """Where :func:`mount_account_routes` put each endpoint."""

    login: str
    logout: str
    register: str | None
    password: str


@dataclass(frozen=True, slots=True)
class _Page:
    """One account page: the service's template when it has one, else the
    platform default."""

    name: str
    default_source: str
    service_owned: bool

    def render(
        self, app: HyperApp, request: Request, context: TemplateContext, status: int
    ) -> Response:
        if self.service_owned:
            return app.render(self.name, context, status, request=request)
        html = app.template_engine.render_string(
            self.default_source, app.template_context(request, context)
        )
        return Response.html(html, status=status)


def _page(app: HyperApp, name: str, default_source: str) -> _Page:
    root = Path(app.templates_dir or "templates")
    return _Page(name, default_source, service_owned=(root / name).is_file())


def _is_htmx(request: Request) -> bool:
    return bool(request.headers.get("hx-request"))


async def _form_values(request: Request) -> dict[str, str]:
    """The posted form's first value per field, for echoing back and ``next``."""
    if not is_form_content_type(request.content_type):
        return {}
    form = await request.form()
    # bounded: DATA_UPLOAD_MAX_NUMBER_FIELDS, enforced by request.form()
    return {name: values[0] for name, values in form.items() if values}


def _redirect(request: Request, url: str) -> Response:
    """Go to ``url`` after a form post: a 303, or for htmx an ``HX-Redirect``."""
    if _is_htmx(request):
        return Response(body=b"", status=200, headers={"HX-Redirect": url})
    return Response.redirect(url, status=303)


def _next_url(request: Request, values: dict[str, str], fallback: str) -> str:
    candidate = values.get("next") or request.GET.get("next", "")
    return candidate if is_safe_redirect_url(candidate) else fallback


def _shown(values: dict[str, str]) -> dict[str, str]:
    """The submitted values a page may echo back: never a password."""
    return {k: v for k, v in values.items() if "password" not in k}


def _account_json(user: User, status: int = 200) -> Response:
    return Response.json({"id": user.id, "username": user.username}, status=status)


def mount_account_routes(
    app: HyperApp,
    *,
    auth: SessionAuth,
    templates: AccountTemplates | bool | None = None,
    json: bool = True,
    prefix: str = "/auth",
    by: LoginField = LoginField.USERNAME,
    allow_register: bool = True,
    register_body: type[RegisterBody] = RegisterBody,
    on_register: OnRegister | None = None,
    session: SessionBuilder | None = None,
    redirect_to: str | Destination = "/",
) -> AccountRoutes:
    """Register the account endpoints under ``prefix``.

    ``POST {prefix}/login``, ``{prefix}/logout``, ``{prefix}/register`` (unless
    ``allow_register=False``) and ``{prefix}/password``. Answered in JSON:

    ====================  ==================================================
    register              201 ``{"id", "username"}`` — signed in; 409 taken;
                          400 with ``errors`` (``errors.password`` from the
                          policy)
    login                 200 ``{"id", "username"}``; 401; 429 + Retry-After
    logout                200 ``{"message"}``
    password              200 ``{"message"}``; 401 anonymous; 400 with
                          ``errors.current_password`` / ``errors.password``;
                          409 changed concurrently; 429
    ====================  ==================================================

    Without ``templates`` the bodies are declared by type
    (:class:`SignInBody` / :class:`EmailSignInBody`, ``register_body``,
    :class:`PasswordChangeBody`), so they are pre-validated, documented in
    OpenAPI and refused with the unified 400 before the handler runs; a JSON
    or a form body is accepted alike.

    With ``templates`` (``True`` for the default names, or an
    :class:`AccountTemplates`), ``GET`` on login/register/password renders the
    page, and a FORM post is answered with a redirect (303, or ``HX-Redirect``
    for htmx) to the safe ``next`` or ``redirect_to`` — a path, or a callable
    of the request answered once it is signed in (a home that depends on the
    account) — or with the page again
    carrying its errors; a JSON post is still answered in JSON when ``json``
    is true. ``by`` is what the login name is matched against
    (``LoginField.EMAIL`` reads an ``email`` field instead of ``username``).
    ``register_body`` may be a subclass of :class:`RegisterBody` taking more
    fields; ``on_register(user, tx, body)`` runs inside the account's
    transaction (grant a role, create a profile row).
    ``session(user, db)`` builds every session these routes issue: on sign-in
    the session for an account whose credentials verified, or None when that
    account may not sign in here (a banned member, say) — refused exactly as a
    wrong password is (:func:`sign_in`); on registration the new account's
    (:func:`register`).
    """
    if not json and not templates:
        raise ValueError("mount_account_routes: json=False needs templates")
    require_async_callable(
        on_register, owner="mount_account_routes", param="on_register"
    )
    require_async_callable(session, owner="mount_account_routes", param="session")
    names = AccountTemplates() if templates is True else templates or None
    routes = AccountRoutes(
        login=f"{prefix}/login",
        logout=f"{prefix}/logout",
        register=f"{prefix}/register" if allow_register else None,
        password=f"{prefix}/password",
    )
    require_sync_callable(
        None if isinstance(redirect_to, str) else redirect_to,
        owner="mount_account_routes",
        param="redirect_to",
    )

    def destination(request: Request) -> str:
        return redirect_to if isinstance(redirect_to, str) else redirect_to(request)

    login_body = EmailSignInBody if by is LoginField.EMAIL else SignInBody
    login_field = "email" if by is LoginField.EMAIL else "username"
    urls = {
        "login": routes.login,
        "logout": routes.logout,
        "register": routes.register or "",
        "password": routes.password,
    }
    pages = (
        None
        if names is None
        else (
            _page(app, names.login, DEFAULT_LOGIN_TEMPLATE),
            _page(app, names.register, DEFAULT_REGISTER_TEMPLATE),
            _page(app, names.password, DEFAULT_PASSWORD_TEMPLATE),
        )
    )

    def page(
        index: int,
        request: Request,
        form: dict[str, str],
        *,
        errors: dict[str, list[str]] | None = None,
        error: str = "",
        status: int = 400,
    ) -> Response:
        errors = errors or {}
        # A page that shows one message for the whole form still says what
        # was wrong when the refusal named fields.
        summary = error or "; ".join(
            m for messages in errors.values() for m in messages
        )
        context: TemplateContext = {
            "form": _shown(form),
            "errors": errors,
            "error": summary,
            "next": _next_url(request, form, ""),
            "login_field": login_field,
            "urls": urls,
        }
        return pages[index].render(app, request, context, status)

    # ── The decisions, one per endpoint. ``form`` is the posted form's values
    # when the answer is a page, None when it is JSON. ──

    async def signed_in(
        request: Request,
        creds: SignInBody | EmailSignInBody,
        form: dict[str, str] | None,
    ) -> Response:
        name = creds.email if isinstance(creds, EmailSignInBody) else creds.username
        result = await sign_in(
            request, name, creds.password, auth=auth, by=by, session=session
        )
        if form is None:
            if not result.ok:
                return result.refusal()
            return result.apply(_account_json(result.user))
        if not result.ok:
            response = page(
                0, request, form, error=result.detail(), status=result.status()
            )
            response.headers.update(result.headers())
            return response
        return result.apply(
            _redirect(request, _next_url(request, form, destination(request)))
        )

    async def registered(
        request: Request, body: RegisterBody, form: dict[str, str] | None
    ) -> Response:
        try:
            if body.email and not is_valid_email(body.email):
                raise ValidationError("email", "Enter a valid email address")
            hook = None if on_register is None else _bind_on_register(on_register, body)
            result = await register(
                request,
                body.username,
                body.password,
                auth=auth,
                email=body.email,
                on_created=hook,
                session=session,
            )
        except (ValidationError, ValidationErrors) as exc:
            if form is None:
                raise
            return page(1, request, form, errors=errors_by_field(exc))
        except PasswordValidationError as exc:
            if form is None:
                raise
            return page(1, request, form, errors={"password": list(exc.messages)})
        except HTTPException as exc:
            if form is None or exc.status_code != 409:
                raise
            return page(
                1, request, form, errors={"username": [str(exc.detail)]}, status=409
            )
        if form is None:
            return result.apply(_account_json(result.user, status=201))
        return result.apply(
            _redirect(request, _next_url(request, form, destination(request)))
        )

    async def changed(
        request: Request, data: PasswordChangeBody, form: dict[str, str] | None
    ) -> Response:
        response = (
            Response.json({"message": "Password changed"})
            if form is None
            else _redirect(request, _next_url(request, form, destination(request)))
        )
        try:
            outcome = await change_own_password(
                request, response, data.current_password, data.new_password, auth=auth
            )
        except PasswordValidationError as exc:
            if form is None:
                raise
            return page(2, request, form, errors={"password": list(exc.messages)})
        if outcome is PasswordChangeOutcome.CHANGED:
            if form is not None:
                flash_success(request, "Your password was changed.")
            return response
        status, field, message = _PASSWORD_REFUSALS[outcome]
        errors = {field: [message]} if field else None
        if form is None:
            return Response.error(status, message, errors=errors)
        return page(2, request, form, errors=errors, error=message, status=status)

    async def logout(request: Request) -> Response:
        signed_out = await sign_out(request, auth=auth)
        if pages is not None and is_form_content_type(request.content_type):
            return signed_out.apply(_redirect(request, routes.login))
        return signed_out.apply(Response.json({"message": "Signed out"}))

    app.post(routes.logout)(logout)

    if pages is None:
        # JSON (or a form a script posts): each body is a typed parameter, so
        # dispatch reads, pre-validates and documents it.
        async def login(request: Request, creds: login_body) -> Response:
            return await signed_in(request, creds, None)

        async def register_route(request: Request, body: register_body) -> Response:
            return await registered(request, body, None)

        async def password_route(
            request: Request, data: PasswordChangeBody
        ) -> Response:
            if auth.session_user_id(request) is None:
                raise HTTPException(401, "Authentication required")
            return await changed(request, data, None)

        app.post(routes.login)(login)
        app.post(routes.password)(password_route)
        if routes.register is not None:
            app.post(routes.register)(register_route)
        return routes

    # Pages: a form post is answered with a page or a redirect, so the body is
    # read here (read_body — the same parsing) and a refusal re-renders.
    def answers_page(request: Request) -> bool:
        return not json or is_form_content_type(request.content_type)

    async def read[M: BaseModel](
        request: Request, model: type[M], index: int
    ) -> tuple[M | None, dict[str, str] | None, Response | None]:
        form = await _form_values(request) if answers_page(request) else None
        try:
            return await read_body(request, model), form, None
        except (ValidationError, ValidationErrors) as exc:
            if form is None:
                raise
            return None, form, page(index, request, form, errors=errors_by_field(exc))

    async def login_page(request: Request) -> Response:
        return page(0, request, {}, status=200)

    async def login_form(request: Request) -> Response:
        creds, form, refused = await read(request, login_body, 0)
        return refused or await signed_in(request, creds, form)

    async def register_page(request: Request) -> Response:
        return page(1, request, {}, status=200)

    async def register_form(request: Request) -> Response:
        body, form, refused = await read(request, register_body, 1)
        return refused or await registered(request, body, form)

    async def password_page(request: Request) -> Response:
        if auth.session_user_id(request) is None:
            return Response.redirect(
                f"{routes.login}?next={routes.password}", status=303
            )
        return page(2, request, {}, status=200)

    async def password_form(request: Request) -> Response:
        if auth.session_user_id(request) is None:
            if not answers_page(request):
                raise HTTPException(401, "Authentication required")
            return _redirect(request, routes.login)
        data, form, refused = await read(request, PasswordChangeBody, 2)
        return refused or await changed(request, data, form)

    app.get(routes.login)(login_page)
    app.post(routes.login)(login_form)
    app.get(routes.password)(password_page)
    app.post(routes.password)(password_form)
    if routes.register is not None:
        app.get(routes.register)(register_page)
        app.post(routes.register)(register_form)
    return routes


_PASSWORD_REFUSALS: frozendict[PasswordChangeOutcome, tuple[int, str, str]] = (
    frozendict(
        {
            PasswordChangeOutcome.WRONG_CURRENT: (
                400,
                "current_password",
                "Current password is incorrect",
            ),
            PasswordChangeOutcome.LOCKED: (429, "", _LOCKED_DETAIL),
            PasswordChangeOutcome.CONFLICT: (
                409,
                "",
                "The password was changed meanwhile — try again",
            ),
        }
    )
)


def _bind_on_register(on_register: OnRegister, body: RegisterBody) -> OnCreated:
    async def created(user: User, tx: Database) -> None:
        await on_register(user, tx, body)

    return created
