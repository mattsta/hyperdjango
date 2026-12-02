"""Seed utilities: the credentials a seed creates and the tokens it hands out.

NEVER hardcode static passwords in seed files. :func:`seed_password` generates
a random one when no explicit value is provided via the settings system
(Django settings / HYPER_* env / .env file)::

    from hyperdjango.auth import seed_password, hash_password

    password = seed_password("admin")
    user = User(username="admin", password_hash=hash_password(password))

A seed that mints tokens hands them out in a file -- the demo stand-in for a
deployment's credential distribution -- through :func:`hand_out_credentials`,
which holds the one rule: a seed never hands out a credential it has not
verified. A seeded database outlives the truth of its token file (the database
was recreated, the signing secret changed, a key was rotated), and a seed that
kept the file because its identities "already exist" handed its readers tokens
the server refuses.
"""

import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from secrets import token_hex

from hyperdjango.auth.validators import PasswordSubject, random_password
from hyperdjango.conf import get_setting
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps, fast_json_loads


def seed_password(username: str, *, setting_name: str = "") -> str:
    """Get or generate a seed password for a user.

    Resolution order:
    1. ``HYPER_SEED_PASSWORD_<USERNAME>`` setting (via get_setting)
    2. ``HYPER_SEED_PASSWORD`` setting (global fallback for all seed users)
    3. Random (:func:`~hyperdjango.auth.validators.random_password`, one the
       password validators accept for ``username``) — printed to stdout

    Args:
        username: The username this password is for (used in setting name + log)
        setting_name: Override the setting name instead of deriving from username

    Returns:
        The password as a plain string (caller must hash_password() it).
    """
    # Per-user setting: HYPER_SEED_PASSWORD_ADMIN, HYPER_SEED_PASSWORD_ALICE, etc.
    if not setting_name:
        setting_name = f"SEED_PASSWORD_{username.upper()}"
    password = get_setting(setting_name)
    if password:
        return password

    # Global fallback: HYPER_SEED_PASSWORD (same password for all seed users)
    password = get_setting("SEED_PASSWORD")
    if password:
        return password

    # Generate random — one the validators accept for this username, so the
    # seed's set_password never refuses it — and print so the operator can
    # record it.
    password = random_password(PasswordSubject(username=username))
    logger.warning(
        "Generated seed password for '{username}': {password}  "
        "(set HYPER_SEED_PASSWORD or HYPER_{setting} to control this)",
        username=username,
        password=password,
        setting=setting_name,
    )
    return password


# ── Handing out minted tokens ──────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SeedCredential:
    """One token a seed hands out, by name.

    Attributes:
        name: The key the token is filed under (an identity's name, a key's
            name) -- what a reader of the file asks for.
        verifies: Whether a token from the file authenticates, NOW, as this
            credential, through the same verify the application runs.
        issue: Mint the credential, or rotate its key when it exists, through
            the platform's own verb. Returns the new raw token, or None when
            the credential cannot be issued (its identity was revoked -- an
            operator's decision a seed does not undo).
    """

    name: str
    verifies: Callable[[str], Awaitable[bool]]
    issue: Callable[[], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class CredentialHandout:
    """What :func:`hand_out_credentials` handed out.

    Attributes:
        path: The token file.
        tokens: Every token now in the file, by name; each one verified or
            issued by this run.
        minted: Names that had no token on file and were issued one.
        reminted: Names whose token on file did not verify and were issued a
            new one.
        withheld: Names that could not be issued (see
            :attr:`SeedCredential.issue`); absent from the file.
        written: Whether the file was rewritten (False when every token on
            file verified and nothing else changed).
    """

    path: Path
    tokens: frozendict[str, str]
    minted: tuple[str, ...]
    reminted: tuple[str, ...]
    withheld: tuple[str, ...]
    written: bool


def read_credential_file(path: Path) -> dict[str, str]:
    """The ``name -> token`` map in ``path``; empty when the file is absent
    or is not such a map (a file a seed cannot read vouches for nothing)."""
    if not path.is_file():
        return {}
    try:
        loaded = fast_json_loads(path.read_text(encoding="utf-8"))
    except ValueError:  # the native codec's refusal; UnicodeDecodeError is one
        logger.warning("Credential file {path} is not JSON; reissuing", path=path)
        return {}
    # isinstance: the file is outside data, and JSON says nothing of its shape.
    if not isinstance(loaded, dict):
        logger.warning("Credential file {path} is not a map; reissuing", path=path)
        return {}
    return {
        name: token
        for name, token in loaded.items()
        if isinstance(token, str) and token
    }


def write_credential_file(path: Path, tokens: dict[str, str]) -> None:
    """Replace ``path`` with ``tokens`` as JSON, mode 0600, atomically.

    Written to a sibling created 0600 (never briefly readable by others),
    flushed to disk, then renamed over ``path``: a reader sees the old file or
    the new one, never a half-written one.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = path.with_name(f".{path.name}.{token_hex(8)}.tmp")
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(fast_json_dumps(tokens) + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        Path(staging).replace(path)
    except BaseException:
        staging.unlink(missing_ok=True)
        raise


async def hand_out_credentials(
    path: Path, credentials: Sequence[SeedCredential]
) -> CredentialHandout:
    """Make ``path`` hold a verified token for every credential in ``credentials``.

    A token already on file is kept only when it verifies; a name whose token
    does not verify, or that has none, is issued one afresh through the
    credential's own mint/rotate verb. The file is rewritten -- atomically,
    0600 -- only when its content changes, so a rerun over a valid file writes
    nothing; a name no credential declares is dropped (nothing vouches for it).
    Every re-minted name is logged.
    """
    held = read_credential_file(path)
    tokens: dict[str, str] = {}
    minted: list[str] = []
    reminted: list[str] = []
    withheld: list[str] = []
    for credential in credentials:
        on_file = held.get(credential.name, "")
        if on_file and await credential.verifies(on_file):
            tokens[credential.name] = on_file
            continue
        issued = await credential.issue()
        if issued is None:
            withheld.append(credential.name)
            continue
        tokens[credential.name] = issued
        (reminted if on_file else minted).append(credential.name)
    written = tokens != held
    if written:
        write_credential_file(path, tokens)
    if reminted:
        logger.warning(
            "Re-minted {n} credential(s) whose token in {path} no longer "
            "verified: {names}",
            n=len(reminted),
            path=path,
            names=", ".join(reminted),
        )
    if minted:
        logger.info(
            "Issued {n} credential(s) that had no token in {path}: {names}",
            n=len(minted),
            path=path,
            names=", ".join(minted),
        )
    if withheld:
        logger.warning(
            "Withheld {names} from {path}: revoked, so not issuable by a seed "
            "(reactivate and rotate it to hand it out again)",
            names=", ".join(withheld),
            path=path,
        )
    return CredentialHandout(
        path=path,
        tokens=frozendict(tokens),
        minted=tuple(minted),
        reminted=tuple(reminted),
        withheld=tuple(withheld),
        written=written,
    )
