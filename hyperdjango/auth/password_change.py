"""Changing a stored account's password: one verb.

A password change is five things, and a path that does four of them is the
defect this module exists to prevent:

1. the new password meets the validators, judged against the account's names
   (:func:`~hyperdjango.auth.validators.hash_chosen_password`) — before
   anything is written;
2. its hash is written to the account's row, through the model's own write
   path (``QuerySet.transition``: one statement, optionally conditional on the
   hash the caller read);
3. once that write has COMMITTED, every other session the account holds ends
   — a stolen session is exactly what a person changing their password is
   trying to get rid of, and a session ended before COMMIT could be
   re-established against the old hash, still the committed one;
4. the session that made the change, when there is one, is kept: re-issued
   under a new id carrying the new password's session hash;
5. a ``PASSWORD_CHANGED`` security event names the account.

:func:`change_password` does all five. It is used by the account holder's own
change (an application's account page), by the password-reset confirmation and
by the admin's password field. ``User.set_password`` is the verb for an
account's FIRST password, before the row exists; it refuses a stored row.

The account is a platform account (``hyper_users``), the one account table:
a caller holding the ``User`` passes it, one holding only its id passes a
:class:`PasswordAccount`. Its sessions end through
:func:`~hyperdjango.auth.permissions.end_user_sessions`, which reaches every
session store the platform has registered.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

from hyperdjango.auth.passwords import verify_password
from hyperdjango.auth.permissions import _DUMMY_HASH, end_user_sessions
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user import User
from hyperdjango.auth.validators import PasswordSubject, hash_chosen_password
from hyperdjango.database import Database, get_db
from hyperdjango.exceptions import register_exception_status
from hyperdjango.query import QuerySet
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.security import SecurityEvent, arecord_auth_event
from hyperdjango.types import ValidatableUser
from hyperdjango.write_authority import authority_objects

__all__ = [
    "ChosenPassword",
    "CurrentPasswordIncorrect",
    "KeptSession",
    "PasswordAccount",
    "PasswordAttemptsBlocked",
    "change_password",
    "choose_password",
    "set_first_password",
]

#: The column a password change writes.
PASSWORD_COLUMN = "password_hash"

# This module is a declared writer of hyper_users.password_hash
# (User.Meta.write_authority); the handle it writes through names it.
_THIS_MODULE = sys.modules[__name__]

#: What a refused proof of the current password says, and where: the field
#: the account holder typed it into.
CURRENT_PASSWORD_FIELD = "current_password"
_CURRENT_PASSWORD_REFUSED = "Current password is incorrect"


class CurrentPasswordIncorrect(Exception):
    """The current password a change was asked to prove does not match.

    A 400 naming ``current_password``: the person typed the wrong password and
    retyping it is the fix. Nothing was written and nothing ended.
    """

    def __init__(self) -> None:
        super().__init__(_CURRENT_PASSWORD_REFUSED)


def _current_password_errors(exc: BaseException) -> dict[str, list[str]]:
    return {CURRENT_PASSWORD_FIELD: [_CURRENT_PASSWORD_REFUSED]}


register_exception_status(
    CurrentPasswordIncorrect, 400, safe_detail=True, errors=_current_password_errors
)


class PasswordAttemptsBlocked(Exception):
    """The address is locked out by the sign-in lockout: too many failed
    password proofs, whether at sign-in or at a password change. Nothing was
    verified. A 429 — wait, then retry."""

    def __init__(self) -> None:
        super().__init__("Too many attempts — please wait a few minutes")


register_exception_status(PasswordAttemptsBlocked, 429, safe_detail=True)


def _password_rows(db: Database) -> QuerySet:
    """The queryset a password hash is written through.

    ``hyper_users`` declares this module the writer of its password column, so
    a generic ``User.objects`` write of it is refused and this module writes
    through the authority's handle.
    """
    return authority_objects(User, _THIS_MODULE).using(db)


@dataclass(frozen=True, slots=True)
class ChosenPassword:
    """A chosen password that met the validators, held only as its hash.

    Built by :func:`choose_password`, for a caller that must refuse a weak
    password before the write that stores it can begin — the admin's form
    refuses at its save hooks, before its transaction opens — and hands the
    result to :func:`change_password` inside it. The hash is kept out of
    ``repr`` so a log line or an audit diff never carries it.
    """

    password_hash: str = field(repr=False)


def choose_password(
    password: str, subject: PasswordSubject | ValidatableUser | None = None
) -> ChosenPassword:
    """The validated hash of ``password``, or ``PasswordValidationError``."""
    return ChosenPassword(hash_chosen_password(password, subject))


@dataclass(frozen=True, slots=True)
class PasswordAccount:
    """The platform account whose password changes, by id, for
    :func:`change_password` — for a caller that holds the account's id and
    not its ``User`` row.

    ``user_id`` is the ``hyper_users`` primary key; ``subject`` names the
    account for the similarity check.
    """

    user_id: int
    subject: PasswordSubject | ValidatableUser = PasswordSubject()


@dataclass(frozen=True, slots=True)
class KeptSession:
    """The session a password change keeps: the one that made the change.

    ``auth`` is the application's session middleware, ``request`` the
    request carrying the session and ``response`` the response its re-issued
    cookie goes on. The response has to exist when the change commits, so a
    handler builds it before the change and returns it after.
    """

    auth: SessionAuth
    request: Request
    response: Response


async def change_password(
    account: User | PasswordAccount,
    new_password: str | ChosenPassword,
    *,
    keep_session: KeptSession | None = None,
    db: Database | None = None,
    expect_hash: str | None = None,
    current_password: str | None = None,
    via: str = "changed by the account holder",
) -> bool:
    """Change a stored account's password; True when the new hash was written.

    ``new_password`` is the password as typed, validated here against the
    account's names (``PasswordValidationError`` names every problem and
    nothing is written), or a :class:`ChosenPassword` already validated by
    :func:`choose_password`.

    ``current_password`` is the account holder's proof, for a change they make
    themselves: it is verified against the hash the row holds NOW (read here,
    not taken from the caller's possibly stale instance), in constant time
    whether or not the row has a password, and before the new one is judged.
    With ``keep_session`` it runs under the sign-in lockout of that session's
    ``SessionAuth`` for the request's address: a locked-out address is
    :class:`PasswordAttemptsBlocked` (429) with nothing verified, a wrong
    password counts as a failed sign-in and is :class:`CurrentPasswordIncorrect`
    (400 naming ``current_password``), a right one clears the address's count.
    The write is then conditional on the verified hash (unless ``expect_hash``
    names one), so a change committed between the proof and the write is not
    overwritten: False, and nothing happened.

    ``expect_hash`` makes the write conditional on the hash the caller read —
    a reset token is bound to that hash, and two confirmations of one token
    must not both land. False means the row was not in that state (or does
    not exist) and nothing happened: no write, no session ended, no event.

    Every other session of the account ends once the write has committed —
    at the COMMIT of the caller's transaction when there is one, at once
    otherwise — then ``keep_session``, if given, is re-issued under a new id
    with the new password's session hash, and ``PASSWORD_CHANGED`` is
    recorded with ``via`` as its detail. A ``keep_session`` whose request is
    not signed in as this account is refused before anything is written.
    """
    user = account if isinstance(account, User) else None
    if user is not None:
        account = PasswordAccount(user_id=user.id, subject=user)
    if keep_session is not None:
        signed_in_as = keep_session.auth.session_user_id(keep_session.request)
        if signed_in_as is None or str(signed_in_as) != str(account.user_id):
            raise ValueError(
                f"keep_session is the session of account {signed_in_as!r}; a "
                f"password change keeps only the changing account's own "
                f"session ({account.user_id!r})"
            )
    target = db if db is not None else get_db()
    if current_password is not None:
        proven = await _prove_current_password(
            account, current_password, keep_session, target
        )
        if expect_hash is None:
            expect_hash = proven
    chosen = (
        new_password
        if isinstance(new_password, ChosenPassword)
        else choose_password(new_password, account.subject)
    )
    expect = {} if expect_hash is None else {"password_hash": expect_hash}
    written = await (
        _password_rows(target)
        .filter(pk=account.user_id)
        .transition(expect=expect, set={"password_hash": chosen.password_hash})
    )
    if written is None:
        return False
    if user is not None:
        # The instance the caller holds describes the row it now is.
        user.record_authority_write(password_hash=chosen.password_hash)
    password_hash = chosen.password_hash
    await target.defer_effect(
        lambda: _after_commit(account, password_hash, keep_session, via)
    )
    return True


async def _prove_current_password(
    account: PasswordAccount,
    current_password: str,
    keep_session: KeptSession | None,
    db: Database,
) -> str:
    """The row's current hash, once ``current_password`` has been verified
    against it; :class:`CurrentPasswordIncorrect` otherwise.

    A row with no password (or no row) runs the same verify against a dummy
    hash, so the time taken says nothing about which it was.
    """
    auth = keep_session.auth if keep_session is not None else None
    request = keep_session.request if keep_session is not None else None
    client_ip = (request.client_ip or "unknown") if request is not None else ""
    if auth is not None and not await auth.aadmit_login_attempt(client_ip):
        raise PasswordAttemptsBlocked
    stored = (
        await _password_rows(db)
        .filter(pk=account.user_id)
        .values_list(PASSWORD_COLUMN, flat=True)
        .first()
    )
    if stored:
        proven = verify_password(current_password, stored)
    else:
        verify_password(current_password, _DUMMY_HASH)
        proven = False
    if not proven:
        if auth is not None:
            await auth.arecord_failed_login(
                client_ip,
                request=request,
                user_id=account.user_id,
                detail="current password refused on a password change",
                counted=True,
            )
        raise CurrentPasswordIncorrect
    if auth is not None:
        await auth.aclear_login_attempts(client_ip)
    return stored


async def set_first_password(
    user_id: int, chosen: ChosenPassword, *, db: Database | None = None
) -> bool:
    """Give a ``hyper_users`` account with no password its first one.

    For a writer that inserts the row before it has the password to put in it
    — the admin's add form inserts the row at its declared defaults and then
    hands the owned columns to their writers. The write is conditional on the
    account having no password yet, so it can never stand in for a change: a
    stored password is changed by :func:`change_password`, which ends the
    account's other sessions. Nothing is ended or recorded here — an account
    that had no password had no session a password could have issued. True
    when the hash was written.
    """
    target = db if db is not None else get_db()
    written = await (
        _password_rows(target)
        .filter(pk=user_id)
        .transition(
            expect={"password_hash": ""},
            set={"password_hash": chosen.password_hash},
        )
    )
    return written is not None


async def _after_commit(
    account: PasswordAccount,
    password_hash: str,
    keep_session: KeptSession | None,
    via: str,
) -> None:
    """End the account's sessions, keep the changing one, record the change."""
    await end_user_sessions(account.user_id)
    request = None
    if keep_session is not None:
        request = keep_session.request
        await keep_session.auth.reissue_session(
            request, keep_session.response, password_hash
        )
    await arecord_auth_event(
        SecurityEvent.PASSWORD_CHANGED, request, user_id=account.user_id, detail=via
    )
