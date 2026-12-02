"""A service identity is one platform chain: mint, rotate, revoke, gate, audit.

What was wrong. Two bundled services — a change-notification hub and a secret
store — each built service-to-service identity by hand: a SignedAPIKeyMixin
identity model with a certificate-fingerprint pin, the name and scope grammar,
a wrapper over token-or-certificate resolution, a TTL cache of the caller's
grants, a gate that audited its own denials through a ContextVar, a batched
access log with a per-row idempotency key, and the mint / revoke / grant /
audit-query endpoints. The copies had drifted: one grammar-checked identity
names and the other accepted any 3..128 characters; one audited an admin
denial as ``denied`` and the other as ``invalid``/``conflict``/``not_found``;
and neither could rotate a leaked token without retiring the identity's name,
because the identity row held exactly one key.

What the fix is. ``hyperdjango.auth.service_identity``: ``ServiceIdentityMixin``
(signing keys derived from the deployment's API-key secrets for the table, a
declared ``TokenConfig.keys`` refused; ``mint`` with the grammar; ``rotate``
with an overlap during which the previous token still authenticates;
``revoke``/``reactivate``), ``ServiceAccessLogMixin`` + ``ServiceAccessLog``
(the batched, idempotent trail), and ``ServiceIdentityAuth`` (a
``ServicePrincipal`` with ``via=SERVICE`` and a cached grant snapshot; an
audited ``gate``; the identity-admin, access-log query and gated-metrics
endpoints). Both services now use it and their copies are gone.

What this proves: a model naming its own signing keys, or no table, is refused
at class creation; the grammar refuses control characters, uppercase and empty
scope lists; a rotation leaves the old token working until its deadline and not
after, a zero-overlap rotation ends it at once, and a second rotation ends the
first rotation's survivor; a revoked identity authenticates with neither token
and a reactivated one does again. Over HTTP: no credential is 401 and audited
anonymously; a token without the scope is 403 and audited under its name and
method; the admin endpoints mint (the token works), refuse a bad name (400,
``invalid``), a taken name (409, ``conflict``) and an unknown name (404,
``not_found``), rotate with an overlap and revoke — each writing its outcome
row, read back through the access-log query with the service's own column; the
gate's principal answers ``via == "service"``; and the grant snapshot is loaded
once per identity until a revoke or rotation invalidates it.

# hyper-test: db_isolated
"""

import asyncio
from datetime import timedelta

from hyperdjango import HyperApp
from hyperdjango.auth.service_identity import (
    ServiceAccessLog,
    ServiceAccessLogMixin,
    ServiceIdentityAuth,
    ServiceIdentityMixin,
    valid_identity_name,
    valid_scopes,
)
from hyperdjango.auth.user import PrincipalVia
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

IDENTITY_TABLE = "svc_identity_test_identities"
LOG_TABLE = "svc_identity_test_access_log"


class Identity(ServiceIdentityMixin, TimestampMixin):
    class Meta:
        table = IDENTITY_TABLE

    class TokenConfig:
        key_display_prefix = "sit_"

    id: int = Field(primary_key=True, auto=True)


class AccessRow(ServiceAccessLogMixin, TimestampMixin):
    class Meta:
        table = LOG_TABLE

    id: int = Field(primary_key=True, auto=True)
    subject: str = Field(default="", index=True)


def class_rules() -> None:
    print("\n── What a service identity model may declare ──")
    try:

        class OwnKeys(ServiceIdentityMixin, TimestampMixin):
            class Meta:
                table = "svc_identity_own_keys"

            class TokenConfig:
                keys = [
                    SigningKey(secret="a-key-from-source-0123456789abcdef", version=1)
                ]
                key_display_prefix = "own_"

            id: int = Field(primary_key=True, auto=True)

        check("a model naming its own signing keys is refused", False)
    except TypeError as exc:
        check(
            "a model naming its own signing keys is refused",
            "key_display_prefix" in str(exc),
            str(exc),
        )
    try:

        class NoTable(ServiceIdentityMixin, TimestampMixin):
            class TokenConfig:
                key_display_prefix = "nt_"

            id: int = Field(primary_key=True, auto=True)

        check("a model with no table is refused", False)
    except TypeError as exc:
        check("a model with no table is refused", "Meta.table" in str(exc), str(exc))

    names = {
        "service:platform-api": True,
        "x:y": True,
        "x": False,
        "Svc:Probe": False,
        "svc: probe": False,
        "svc:\x00probe": False,
        "-svc": False,
        "a" * 129: False,
    }
    check(
        "identity names follow the grammar",
        all(valid_identity_name(n) is ok for n, ok in names.items()),
    )
    scopes = {
        "read": True,
        "read, write,": True,
        "*": True,
        "": False,
        "Bad Scope!": False,
        ",".join(["read"] * 200): False,
    }
    check(
        "scope lists follow the grammar",
        all(valid_scopes(s) is ok for s, ok in scopes.items()),
    )


async def model_rules(db: Database) -> None:
    print("\n── Mint, rotate, revoke ──")
    try:
        await Identity.mint("Bad Name", "read")
        check("mint refuses a name outside the grammar", False)
    except ValueError:
        check("mint refuses a name outside the grammar", True)

    first = await Identity.mint("service:rotating", "read")
    check("a minted token verifies", (await Identity.verify(first.raw_key)) is not None)

    rotated = await Identity.rotate("service:rotating", overlap=timedelta(hours=1))
    check("rotating an active identity returns a new token", rotated is not None)
    new_id = await Identity.verify(rotated.raw_key)
    old_id = await Identity.verify(first.raw_key)
    check(
        "the new token and, inside the overlap, the old one both authenticate",
        new_id is not None and old_id is not None and new_id.id == old_id.id,
    )
    check(
        "the overlap deadline is reported",
        rotated.previous_valid_until is not None,
    )
    # The deadline passes: the old token stops, the new one does not.
    await db.execute(
        f"UPDATE {IDENTITY_TABLE} SET previous_key_expires_at = now() - interval '1 second'"
        " WHERE name = $1",
        "service:rotating",
    )
    check(
        "past the deadline the old token no longer authenticates",
        (await Identity.verify(first.raw_key)) is None
        and (await Identity.verify(rotated.raw_key)) is not None,
    )

    second = await Identity.rotate("service:rotating", overlap=timedelta(hours=1))
    third = await Identity.rotate("service:rotating", overlap=timedelta(0))
    check(
        "a zero-overlap rotation ends the previous token at once",
        (await Identity.verify(second.raw_key)) is None
        and third.previous_valid_until is None,
    )
    check(
        "…and a second rotation ends the first rotation's survivor",
        (await Identity.verify(rotated.raw_key)) is None
        and (await Identity.verify(third.raw_key)) is not None,
    )
    check(
        "rotating an unknown identity finds nothing",
        (await Identity.rotate("service:nobody", overlap=timedelta(0))) is None,
    )

    revoked = await Identity.revoke("service:rotating")
    check(
        "a revoked identity authenticates with no token",
        revoked is not None and (await Identity.verify(third.raw_key)) is None,
    )
    check(
        "reactivating it restores its current token",
        (await Identity.reactivate("service:rotating")) == revoked
        and (await Identity.verify(third.raw_key)) is not None,
    )
    check(
        "reactivating an active identity finds nothing to reactivate",
        (await Identity.reactivate("service:rotating")) is None,
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def http_rules(db: Database) -> None:
    print("\n── The authority over HTTP ──")
    loads: list[int] = []

    async def grants(identity_id: int) -> frozenset[str]:
        loads.append(identity_id)
        return frozenset({"a/"})

    access = ServiceAccessLog(AccessRow, flush_interval_seconds=60.0, flush_batch=1000)
    auth: ServiceIdentityAuth[Identity, frozenset[str]] = ServiceIdentityAuth(
        Identity, grants=grants, access_log=access, cache_ttl_seconds=300.0
    )
    app = HyperApp(title="service-identity", debug=False, database=DB_URL)
    auth.mount_identity_admin(
        app,
        prefix="/admin/identities",
        scope="admin",
        default_scopes="read",
        target_field="subject",
    )
    auth.mount_access_log_query(
        app,
        path="/audit",
        scope="admin",
        filters=("identity", "action", "outcome"),
        columns=("subject",),
    )

    @app.get("/thing")
    async def thing(request):
        caller = await auth.gate(request, action="read", scope="read", subject="a/b")
        return Response.json(
            {
                "name": caller.name,
                "via": str(caller.via),
                "grants": sorted(caller.grants),
            }
        )

    admin = await Identity.mint("operator:admin", "admin,read")
    reader = await Identity.mint("service:reader", "read")
    probe = await Identity.mint("service:probe", "probe")
    client = TestClient(app)

    check("no credential is 401", client.get("/thing").status == 401)
    check(
        "a token without the scope is 403",
        client.get("/thing", headers=bearer(probe.raw_key)).status == 403,
    )
    ok = client.get("/thing", headers=bearer(reader.raw_key))
    body = ok.json() if ok.status == 200 else {}
    check(
        "a granted caller is a service principal carrying its grants",
        body
        == {
            "name": "service:reader",
            "via": PrincipalVia.SERVICE.value,
            "grants": ["a/"],
        },
        f"{ok.status} {ok.text()[:160]}",
    )
    client.get("/thing", headers=bearer(reader.raw_key))
    check(
        "the grant snapshot is loaded once per identity",
        loads.count(reader.instance.id) == 1,
        str(loads),
    )

    created = client.post(
        "/admin/identities",
        json={"name": "service:new", "scopes": "read"},
        headers=bearer(admin.raw_key),
    )
    token = created.json().get("token", "") if created.status == 201 else ""
    check(
        "an admin mints an identity whose token works",
        created.status == 201
        and client.get("/thing", headers=bearer(token)).status == 200,
        f"{created.status} {created.text()[:160]}",
    )
    check(
        "a name outside the grammar is 400",
        client.post(
            "/admin/identities", json={"name": "X"}, headers=bearer(admin.raw_key)
        ).status
        == 400,
    )
    check(
        "a taken name is 409",
        client.post(
            "/admin/identities",
            json={"name": "service:new"},
            headers=bearer(admin.raw_key),
        ).status
        == 409,
    )
    check(
        "a reader cannot mint",
        client.post(
            "/admin/identities",
            json={"name": "service:sneaky"},
            headers=bearer(reader.raw_key),
        ).status
        == 403,
    )

    before = len(loads)
    rotated = client.post(
        "/admin/identities/service:reader/rotate",
        json={"overlap_seconds": 600},
        headers=bearer(admin.raw_key),
    )
    new_token = rotated.json().get("token", "") if rotated.status == 200 else ""
    check(
        "a rotation hands out a new token while the old one still works",
        rotated.status == 200
        and rotated.json()["previous_valid_until"] is not None
        and client.get("/thing", headers=bearer(new_token)).status == 200
        and client.get("/thing", headers=bearer(reader.raw_key)).status == 200,
        f"{rotated.status} {rotated.text()[:160]}",
    )
    check(
        "the rotation dropped the cached grant snapshot",
        len(loads) == before + 1,
        str(loads),
    )
    check(
        "a rotation overlap past the maximum is 400",
        client.post(
            "/admin/identities/service:reader/rotate",
            json={"overlap_seconds": 10**9},
            headers=bearer(admin.raw_key),
        ).status
        == 400,
    )
    check(
        "revoking an unknown identity is 404",
        client.delete(
            "/admin/identities/service:ghost", headers=bearer(admin.raw_key)
        ).status
        == 404,
    )
    check(
        "a revoked identity's tokens stop",
        client.delete(
            "/admin/identities/service:reader", headers=bearer(admin.raw_key)
        ).status
        == 200
        and client.get("/thing", headers=bearer(new_token)).status == 401
        and client.get("/thing", headers=bearer(reader.raw_key)).status == 401,
    )

    print("\n── The access trail ──")
    audit = client.get(
        "/audit", query_string="limit=500", headers=bearer(admin.raw_key)
    )
    entries = audit.json()["entries"] if audit.status == 200 else []
    rows = {(e["action"], e["outcome"], e["identity"], e["subject"]) for e in entries}
    expected = {
        ("read", "denied", "", "a/b"),
        ("read", "denied", "service:probe", "a/b"),
        ("admin_identity", "ok", "operator:admin", "service:new"),
        ("admin_identity", "invalid", "operator:admin", "X"),
        ("admin_identity", "conflict", "operator:admin", "service:new"),
        ("admin_identity", "denied", "service:reader", ""),
        ("admin_rotate", "ok", "operator:admin", "service:reader"),
        ("admin_rotate", "invalid", "operator:admin", "service:reader"),
        ("admin_revoke", "not_found", "operator:admin", "service:ghost"),
        ("admin_revoke", "ok", "operator:admin", "service:reader"),
    }
    check(
        "every gated outcome is one row, named by the service's own column",
        expected <= rows,
        str(sorted(expected - rows)),
    )
    token_rows = [e for e in entries if e["identity"] == "service:probe"]
    check(
        "a denial after authentication records how the caller authenticated",
        bool(token_rows) and all(e["auth_method"] == "token" for e in token_rows),
    )
    check(
        "an audit read filters by column",
        all(
            e["action"] == "admin_revoke"
            for e in client.get(
                "/audit",
                query_string="action=admin_revoke",
                headers=bearer(admin.raw_key),
            ).json()["entries"]
        ),
    )
    rows_in_db = await db.query_val(f"SELECT count(*) FROM {LOG_TABLE}")
    check(
        "each access row was written once",
        rows_in_db
        == await db.query_val(
            f"SELECT count(DISTINCT idempotency_key) FROM {LOG_TABLE}"
        ),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        for table in (IDENTITY_TABLE, LOG_TABLE):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await create_table_for_model(Identity, db=db)
        await create_table_for_model(AccessRow, db=db)
        indexed = await db.query_val(
            "SELECT count(*) FROM pg_indexes WHERE schemaname = current_schema()"
            " AND tablename = $1 AND indexdef LIKE '%(created_at)%'",
            LOG_TABLE,
        )
        check("the access log's created_at is indexed for retention", indexed == 1)
        await model_rules(db)
        await http_rules(db)
    finally:
        for table in (IDENTITY_TABLE, LOG_TABLE):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()


def main() -> bool:
    class_rules()
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
