"""``hyper jobs keys mint|list|revoke``: the job engine's user API keys
(:class:`~hyperdjango.jobs.keys.JobsUserAPIKey`) from the command line.

A deploy script, a cron job or a dashboard on another host reads (``jobs.view``)
or acts (``jobs.operate``) on the front's API with a key owned by one platform
account. Its owner mints one signed in at ``POST /api/keys``; an operator
mints, lists and revokes them here, through the same verbs the routes run
(:mod:`hyperdjango.auth.key_routes`): the scopes held to the set the front
declares, a bounded lifetime, ``USER_API_KEY_MAX_ACTIVE`` per account, the
plaintext key printed once and never stored::

    hyper jobs keys mint --user deploy --scopes jobs.view,jobs.operate --expires-in-seconds 86400
    hyper jobs keys list --user deploy
    hyper jobs keys revoke --user deploy --key KEY_ID

The keys live beside the accounts that own them -- ``hyper_users`` and
``jorb_api_key``, on the database the front signs people in against -- so
these verbs open that one: ``--accounts-database``, else the platform's
``DATABASE_URL`` (never ``JOB_ENGINE_DATABASE_URL``, which may be another).

Importing the key model derives its signing keys from the deployment's
secrets, so only these verbs load it: a worker or another ``hyper jobs``
command never has a secret demanded of it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from hyperdjango.commands import (
    JsonFlag,
    Option,
    command,
    command_group,
    echo,
    echo_json,
)
from hyperdjango.conf import resolve_database_url
from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from hyperdjango.termout import (
    ConfigProblem,
    fail,
    print_success,
    print_table,
    print_warning,
)
from hyperdjango.validation.core.coercion import format_datetime
lazy from hyperdjango.auth.key_routes import (
    list_user_api_keys,
    mint_user_api_key,
    revoke_user_api_key,
)
lazy from hyperdjango.auth.user import User

from .commandline import GROUP, JobsOptions
lazy from .keys import API_KEY_SCOPES, JobsUserAPIKey


@dataclass(frozen=True, slots=True)
class KeysOptions:
    """The database the keys and their owners live on."""

    accounts_database: Annotated[
        str | None,
        Option(
            "PostgreSQL URL of the database the front signs people in against "
            "(hyper_users, jorb_api_key). Default: the platform's DATABASE_URL"
        ),
    ] = None


command_group(
    f"{GROUP} keys",
    help=(
        "The job engine's user API keys (jobs.view / jobs.operate): mint one "
        "for an account, list an account's live keys, revoke one."
    ),
    options=KeysOptions,
)

UserName = Annotated[str, Option("The account that owns the key (its username)")]


async def _open(keys: KeysOptions) -> Database:
    url = keys.accounts_database or resolve_database_url()
    if not url:
        fail(
            "No database configured",
            "Pass --accounts-database or set DATABASE_URL (HYPER_DATABASE_URL).",
            problem=ConfigProblem,
        )
    database = Database(url, max_size=2)
    await database.connect()
    return database


async def _account(database: Database, username: str) -> User:
    account = await User.objects.using(database).filter(username=username).first()
    if account is None:
        fail(f"No account {username!r}")
    return account


@command(name=f"{GROUP} keys mint")
async def keys_mint(
    options: JobsOptions,
    keys: KeysOptions,
    user: UserName,
    scopes: Annotated[
        str,
        Option(
            "Comma-separated scopes: jobs.view, jobs.operate, or * (every "
            "permission the owner holds)"
        ),
    ] = "*",
    name: Annotated[str, Option("A name for the key (shown in listings)")] = "",
    expires_in_seconds: Annotated[
        int | None,
        Option(
            "Seconds until it stops working (default and most: "
            "USER_API_KEY_MAX_LIFETIME_SECONDS)",
            ge=1,
        ),
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Mint a key for an account and print it, once"""

    database = await _open(keys)
    try:
        account = await _account(database, user)
        try:
            minted = await mint_user_api_key(
                JobsUserAPIKey,
                account.id,
                name=name,
                scopes=[s.strip() for s in scopes.split(",") if s.strip()],
                allowed_scopes=API_KEY_SCOPES,
                expires_in_seconds=expires_in_seconds,
                db=database,
            )
        except HTTPException as exc:
            fail(str(exc.detail))
    finally:
        await database.disconnect()
    if output_json:
        echo_json(
            {
                "key": minted.key,
                "id": minted.id,
                "name": minted.name,
                "key_prefix": minted.key_prefix,
                "scopes": list(minted.scopes),
                "expires_at": format_datetime(minted.expires_at),
            }
        )
        return
    print_success(f"Minted key {minted.id} for {user} ({','.join(minted.scopes)})")
    echo(minted.key)
    print_warning(
        f"Shown once: store it now. It expires {format_datetime(minted.expires_at)}."
    )


@command(name=f"{GROUP} keys list")
async def keys_list(
    options: JobsOptions,
    keys: KeysOptions,
    user: UserName,
    output_json: JsonFlag = False,
) -> None:
    """An account's live keys, newest first (never a key itself)"""

    database = await _open(keys)
    try:
        account = await _account(database, user)
        listed = await list_user_api_keys(JobsUserAPIKey, account.id, db=database)
    finally:
        await database.disconnect()
    rows = [
        {
            "id": k.get_external_id(),
            "name": k.name,
            "key_prefix": k.key_prefix,
            "scopes": k.scopes,
            "expires_at": None
            if k.expires_at is None
            else format_datetime(k.expires_at),
        }
        for k in listed
    ]
    if output_json:
        echo_json(rows)
        return
    if not rows:
        print_warning(f"{user} holds no live keys")
        return
    print_table(
        ["ID", "Name", "Prefix", "Scopes", "Expires"],
        [
            [r["id"], r["name"], r["key_prefix"], r["scopes"], r["expires_at"] or ""]
            for r in rows
        ],
    )


@command(name=f"{GROUP} keys revoke")
async def keys_revoke(
    options: JobsOptions,
    keys: KeysOptions,
    user: UserName,
    key: Annotated[str, Option("The key's id, from `hyper jobs keys list`")],
    output_json: JsonFlag = False,
) -> None:
    """Revoke one of an account's keys: it stops working now"""

    database = await _open(keys)
    try:
        account = await _account(database, user)
        revoked = await revoke_user_api_key(
            JobsUserAPIKey, key, actor_id=account.id, db=database
        )
    finally:
        await database.disconnect()
    if not revoked:
        fail(f"{user} holds no live key {key}")
    if output_json:
        echo_json({"user": user, "key": key, "revoked": True})
    else:
        print_success(f"Revoked key {key} of {user}")


__all__ = ["KeysOptions", "keys_list", "keys_mint", "keys_revoke"]
