#!/usr/bin/env python3
# hyper-test: db_isolated
"""One-time links: signed, expiring, single-use (``hyperdjango.onetime``).

Over a real database:

* a minted link is read back by ``peek`` without being spent, and spent once
  by ``consume`` — the second consume, and a peek after it, are USED;
* a token that was not signed for the purpose — garbage, one bit changed,
  another purpose's token — is FORGED, refused before any read; a signed
  token naming no row is UNKNOWN;
* expiry is the row's, judged by the given instant: past it, EXPIRED, and
  the link cannot be spent;
* an action the purpose does not declare is refused at mint;
* eight threads consuming one link at once: exactly one gets it;
* the row stores the tenant it was minted in (its kind beside its id: a
  plain tenant sharing an organization's id reads back as the plain tenant)
  and only the reference's hash.

Peak RSS: 150 MB measured.
"""

import asyncio
import threading
from datetime import timedelta

from hyperdjango.audit import EntityRef
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.onetime import (
    LinkPurpose,
    LinkRefusal,
    LinkRefused,
    OneTimeLink,
    consume,
    mint,
    peek,
    register_link_purpose,
)
from hyperdjango.orgs import org_context
from hyperdjango.tenancy import TenantKind, TenantRef, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.threadstart import platform_thread

DB_URL = isolated_database_url()
PURPOSE = "test.incident"
OTHER = "test.other"
_THREADS = 8

register_link_purpose(
    LinkPurpose(PURPOSE, frozenset({"ack", "resolve"}), ttl=timedelta(hours=1))
)
register_link_purpose(LinkPurpose(OTHER, frozenset({"ack"})))


async def _refusal(coro) -> LinkRefusal | None:
    try:
        await coro
    except LinkRefused as exc:
        return exc.reason
    return None


async def run_tests() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    for model in (User, OneTimeLink):
        await create_table_for_model(model, db=db, drop=True)
    user = User(username="ot-ana", email="ana@example.test")
    await user.save()
    subject = EntityRef("incident", 42)
    now = utc_now()

    print("\n── Once ──")
    with org_context(7):
        token = await mint(
            PURPOSE, subject, user_id=user.id, action="ack", at=now, db=db
        )
    seen = await peek(PURPOSE, token, at=now, db=db)
    spent = await consume(PURPOSE, token, at=now, db=db)
    check(
        "peek reads it without spending it; consume spends it",
        seen.action == "ack"
        and seen.subject == subject
        and spent.id == seen.id
        and spent.user_id == user.id
        and spent.tenant is not None
        and (spent.tenant.kind, spent.tenant.tenant_id) == (TenantKind.ORGANIZATION, 7),
        repr(spent),
    )
    stored = await db.query_one(
        "SELECT tenant_kind, tenant_id, tenant_hierarchy, tenant_slug "
        "FROM hyper_onetime_links WHERE id = $1",
        spent.id,
    )
    check(
        "the row stores the tenant it was minted in as its columns (kind, id, "
        "hierarchy, slug)",
        (stored["tenant_kind"], stored["tenant_id"]) == ("org", 7)
        and list(stored["tenant_hierarchy"]) == []
        and stored["tenant_slug"] == "",
        repr(stored),
    )
    # One id, two id spaces: a plain tenant 7's link reads back as the plain
    # tenant, never as organization 7.
    with tenant_context(7, slug="seven"):
        plain = await mint(
            PURPOSE, subject, user_id=user.id, action="ack", at=now, db=db
        )
    unscoped = await mint(
        PURPOSE, subject, user_id=user.id, action="ack", at=now, db=db
    )
    plain_link = await peek(PURPOSE, plain, at=now, db=db)
    check(
        "a link minted in a plain tenant with the organization's id carries "
        "that kind back: the holder cannot read it as the organization",
        plain_link.tenant == TenantRef(7, (), TenantKind.TENANT, "seven")
        and not plain_link.tenant.is_organization
        and (await peek(PURPOSE, unscoped, at=now, db=db)).tenant is None,
        repr(plain_link.tenant),
    )
    check(
        "spent once: consume again, or peek, is USED",
        await _refusal(consume(PURPOSE, token, at=now, db=db)) is LinkRefusal.USED
        and await _refusal(peek(PURPOSE, token, at=now, db=db)) is LinkRefusal.USED,
    )
    row = await OneTimeLink.objects.filter(id=spent.id).first()
    assert row is not None
    check(
        "the row stores the reference's hash, never the token",
        len(row.reference_hash) == 64 and row.reference_hash not in token,
    )

    print("\n── Forged, unknown, expired ──")
    fresh = await mint(
        PURPOSE, subject, user_id=user.id, action="resolve", at=now, db=db
    )
    flipped = fresh[:-2] + ("A" if fresh[-2] != "A" else "B") + fresh[-1]
    other = await mint(OTHER, subject, user_id=user.id, action="ack", at=now, db=db)
    check(
        "garbage, a changed character, another purpose's token: FORGED",
        await _refusal(consume(PURPOSE, "not-a-token", db=db)) is LinkRefusal.FORGED
        and await _refusal(consume(PURPOSE, flipped, db=db)) is LinkRefusal.FORGED
        and await _refusal(consume(PURPOSE, other, db=db)) is LinkRefusal.FORGED,
    )
    late = now + timedelta(hours=2)
    check(
        "past its expiry: EXPIRED, and it cannot be spent",
        await _refusal(peek(PURPOSE, fresh, at=late, db=db)) is LinkRefusal.EXPIRED
        and await _refusal(consume(PURPOSE, fresh, at=late, db=db))
        is LinkRefusal.EXPIRED
        and (await consume(PURPOSE, fresh, at=now, db=db)).action == "resolve",
    )
    try:
        await mint(PURPOSE, subject, user_id=user.id, action="delete", db=db)
    except ValueError:
        undeclared = True
    else:
        undeclared = False
    check("an action the purpose does not declare is refused at mint", undeclared)

    print("\n── Concurrency ──")
    contested = await mint(
        PURPOSE, subject, user_id=user.id, action="ack", at=now, db=db
    )
    start = threading.Barrier(_THREADS)
    won: list[int] = []
    lost: list[LinkRefusal] = []
    lock = threading.Lock()

    def runner():
        def one() -> None:
            async def go() -> None:
                start.wait()
                try:
                    link = await consume(PURPOSE, contested, at=now, db=db)
                except LinkRefused as exc:
                    with lock:
                        lost.append(exc.reason)
                    return
                with lock:
                    won.append(link.id)

            asyncio.run(go())

        return one

    threads = [platform_thread(runner(), name=f"onetime-{n}") for n in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        await asyncio.to_thread(thread.join)
    check(
        f"{_THREADS} threads consume one link at once: exactly one gets it",
        len(won) == 1 and lost == [LinkRefusal.USED] * (_THREADS - 1),
        f"{won} {lost}",
    )


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
