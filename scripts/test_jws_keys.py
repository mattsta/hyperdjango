"""The platform's signing keys as rows (``hyperdjango.jws.JwsKey``).

Against real tables in this file's own schema:

* a generated key is stored with its private seed encrypted (the column
  holds ciphertext, never the seed) and signs through ``load_keyring``;
* rotation: a successor generated ahead of its window is published beside
  the current key; before its ``not_before`` the old key signs, after it the
  successor does, and a token of either verifies against the published keys
  during the overlap;
* revocation: a revoked key never signs again, is listed by
  ``revoked_kids`` and is no longer published;
* the keyring is a snapshot per change of the keys: two loads with nothing
  generated or revoked between them share it (the seeds decrypted once),
  and a key generated or revoked is seen by the very next load;
* ``hyper doctor security/jws_keys``: PASS with a successor in place; WARN
  when the current key is within 14 days of its end with no successor; FAIL
  when a purpose has keys but none valid now; SKIP where the table does not
  exist.

Peak RSS: about 80 MB from the run JSON (a few rows).

Run: uv run hyper-test jws_keys
"""

# hyper-test: db_isolated

import asyncio
from datetime import datetime, timedelta

from hyperdjango.canonical import jcs
from hyperdjango.database import Database, set_db
from hyperdjango.doctor import CheckStatus
from hyperdjango.doctor._checks_jws import read_jws_keys
from hyperdjango.jws import (
    JwsKey,
    generate_key,
    load_keyring,
    published_keys,
    revoke_key,
    revoked_kids,
    verify,
)
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
PURPOSE = "irx"
DAY = timedelta(days=1)


async def _now(db: Database) -> datetime:
    return await db.query_val("SELECT clock_timestamp()")


async def run(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {JwsKey._meta.table}")
    skipped = await read_jws_keys(db)
    await create_table_for_model(JwsKey, db=db)
    check(
        "the doctor skips an application with no keys table",
        skipped.status is CheckStatus.SKIP,
        skipped.message,
    )
    now = await _now(db)
    first = await generate_key(
        PURPOSE, "2026-09a", not_before=now - DAY, expires=now + 10 * DAY, db=db
    )
    stored = await db.query_val(
        f"SELECT private_key FROM {JwsKey._meta.table} WHERE kid = $1", first.kid
    )
    ring = await load_keyring(PURPOSE, now, db)
    token = ring.sign(jcs({"hello": "irx"}), at=now)
    published = {k.kid: k for k in await published_keys(PURPOSE, now, db)}
    check(
        "a generated key's seed is stored encrypted (never the seed itself) and "
        "the keyring signs with it; its token verifies against the published key",
        stored
        and first.private is not None
        and first.private.hex() not in str(stored)
        and ring.current == first.kid
        and verify(token, published.get, at=now).kid == first.kid,
    )
    warned = await read_jws_keys(db)
    check(
        "the current key 10 days from its end with no successor: WARN naming it",
        warned.status is CheckStatus.WARN and first.kid in warned.message,
        warned.message,
    )
    successor = await generate_key(
        PURPOSE, "2026-10a", not_before=now + 7 * DAY, expires=now + 100 * DAY, db=db
    )
    calm = await read_jws_keys(db)
    before = await load_keyring(PURPOSE, now, db)
    reused = await load_keyring(PURPOSE, now, db)
    after = await load_keyring(PURPOSE, now + 8 * DAY, db)
    both = {k.kid: k for k in await published_keys(PURPOSE, now, db)}
    new_token = after.sign(jcs({"hello": "irx"}), at=now + 8 * DAY)
    check(
        "rotation: the successor is published a week ahead; the old key signs "
        "until the successor's window opens, then the successor does; during "
        "the overlap a token of either verifies; the doctor passes",
        set(both) == {first.kid, successor.kid}
        and before.current == first.kid
        and after.current == successor.kid
        and verify(token, both.get, at=now + 8 * DAY).kid == first.kid
        and verify(new_token, both.get, at=now + 8 * DAY).kid == successor.kid
        and calm.status is CheckStatus.PASS,
        calm.message,
    )
    check(
        "with no key generated or revoked between them, two loads share one "
        "snapshot: the same key objects, decrypted once",
        [k is r for k, r in zip(before.keys, reused.keys, strict=True)]
        == [True] * len(before.keys),
    )
    revoked = await revoke_key(PURPOSE, first.kid, reason="compromised", db=db)
    again = await revoke_key(PURPOSE, first.kid, reason="twice", db=db)
    no_current = await read_jws_keys(db)
    refused: str = ""
    try:
        await load_keyring(PURPOSE, now, db)
    except LookupError as exc:
        refused = str(exc)
    check(
        "revocation: the key is listed revoked, no longer published, never "
        "signs again (no key is valid before the successor's window: the "
        "keyring is refused, and the doctor FAILs); revoking twice does nothing",
        revoked
        and not again
        and await revoked_kids(PURPOSE, db) == [first.kid]
        and {k.kid for k in await published_keys(PURPOSE, now, db)} == {successor.kid}
        and "no irx signing key" in refused
        and no_current.status is CheckStatus.FAIL,
        f"{refused} {no_current.message}",
    )


def main() -> bool:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
