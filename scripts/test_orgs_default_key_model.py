# hyper-test: db_isolated
"""The platform's organization key model, minted and revoked by the write authority.

What was wrong: every organization-aware service declared its own concrete
``OrgAPIKeyMixin`` model — five near-identical classes differing in table and
display prefix — and three of them (hyperai, hyperticket, metering_api) minted
keys with ``Model.generate(org_id=..., created_by_user_id=...)`` in handlers and
seeds. That path checked no permission inside the organization, wrote no
audit record, and from hyperai's account page let a member's key mint an
unrestricted key. Revocation was a row filter plus ``Model.deactivate``,
authorizing any member to take down any member's integration.

``hyperdjango.orgs.keys.OrgAPIKey`` is the one model (table
``hyper_org_api_keys``, signing keys from ``api_key_signing_keys``, prefix
``ORG_API_KEY_PREFIX``, a signed public id), and ``OrgService.create_api_key``
/ ``revoke_api_key`` are the one mint and revoke; the services use both and a
gate refuses ``.generate(`` on an organization key model under ``services/``.

What the test proves, against a real database:

- the model's table, display prefix and signed public id round trip;
- a key minted through ``OrgService.create_api_key`` starts with the
  configured prefix, is recorded in the organization's audit trail, and
  authenticates through ``OrgAPIKeyAuth`` as its creator inside its
  organization;
- revocation by public id through ``revoke_api_key`` refuses the key on the
  next request, a plain member cannot revoke the owner's key, and a key id
  from another organization is not found;
- ``ORG_API_KEY_PREFIX`` refuses a value that is not a lowercase prefix
  ending in ``_``;
- nothing in ``hyperdjango/`` imports the model's module, so importing the
  organizations package never derives its signing keys.
"""

import ast
import asyncio
from pathlib import Path

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.conf import SETTING_DEFINITIONS
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.metering import MeterEngine
from hyperdjango.models import create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth
from hyperdjango.orgs.keys import ORG_API_KEY_TABLE, OrgAPIKey
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.policy import OrgPolicy, OrgShape
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
REPO = Path(__file__).resolve().parent.parent

POLICY = OrgPolicy.preset(OrgShape.WORKSPACES, personal_org=False, direct_add=True)


async def _echo(request):
    return request


def model_shape() -> None:
    print("\n── The model ──")
    check(
        "it lives in hyper_org_api_keys",
        OrgAPIKey._meta.table == ORG_API_KEY_TABLE == "hyper_org_api_keys",
        OrgAPIKey._meta.table,
    )
    check(
        "its keys carry the configured display prefix",
        OrgAPIKey._key_display_prefix == "sk_org_",
        OrgAPIKey._key_display_prefix,
    )
    public = OrgAPIKey.encode_external_id(41)
    check(
        "its public id is opaque and decodes back to the row",
        public != "41" and OrgAPIKey.decode_external_id(public) == 41,
        public,
    )
    validator = SETTING_DEFINITIONS["ORG_API_KEY_PREFIX"].validator
    refused: list[str] = []
    for bad in ("SK_ORG_", "sk-org-", "sk_org", "_sk_", "9sk_"):
        try:
            validator(bad)
        except ValueError:
            refused.append(bad)
    check(
        "ORG_API_KEY_PREFIX refuses a prefix that is not lowercase and _-terminated",
        len(refused) == 5,
        str(refused),
    )
    validator("sk_acme2_")


def nothing_imports_the_model() -> None:
    print("\n── The organizations package does not import it ──")
    importers: list[str] = []
    for path in sorted((REPO / "hyperdjango").rglob("*.py")):
        if path.name == "keys.py" and path.parent.name == "orgs":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module == "hyperdjango.orgs.keys"
            ):
                importers.append(str(path.relative_to(REPO)))
            elif isinstance(node, ast.ImportFrom) and node.module == "hyperdjango.orgs":
                if any(alias.name == "keys" for alias in node.names):
                    importers.append(str(path.relative_to(REPO)))
    check(
        "no framework module imports hyperdjango.orgs.keys",
        importers == [],
        str(importers),
    )


async def minted_and_revoked() -> None:
    print("\n── Minted and revoked by the write authority ──")
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {ORG_API_KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        await create_table_for_model(OrgAPIKey, db=db)
        engine = MeterEngine(db)
        await engine.ensure_tables()
        orgs = OrgService(db, POLICY, engine=engine, api_key_model=OrgAPIKey)

        owner = await User.objects.create(
            username="dk-owner", email="dk-owner@example.test", password_hash="x"
        )
        member = await User.objects.create(
            username="dk-member", email="dk-member@example.test", password_hash="x"
        )
        acme = await orgs.create_org(owner, "dk-acme", "Acme")
        other = await orgs.create_org(owner, "dk-other", "Other")
        await orgs.add_member(owner, acme, member, roles=("member",))

        key, raw_key = await orgs.create_api_key(owner, acme, name="ci")
        check(
            "the minted key carries the platform prefix",
            raw_key.startswith("sk_org_") and key.key_prefix.startswith("sk_org_"),
            key.key_prefix,
        )
        audited = await ActivityEvent.objects.filter(
            tenant_id=acme.id, verb="create_api_key", target_id=str(key.id)
        ).count()
        check("the minting is in the audit trail", audited == 1, str(audited))

        auth = OrgAPIKeyAuth(model=OrgAPIKey, db=db)
        request = Request(
            method="GET", path="/", headers={"authorization": f"Bearer {raw_key}"}
        )
        await auth(request, _echo)
        check(
            "it authenticates as its creator inside its organization",
            request.user.id == owner.id and request.user.org_id == acme.id,
            f"{request.user.id} {request.user.org_id}",
        )

        key_id = OrgAPIKey.decode_external_id(key.get_external_id())
        try:
            await orgs.revoke_api_key(member, acme, key_id)
            member_refused = False
        except OrgAuthorizationError:
            member_refused = True
        check("a plain member cannot revoke the owner's key", member_refused)
        check(
            "a key id from another organization is not found",
            await orgs.revoke_api_key(owner, other, key_id) is None,
        )
        revoked = await orgs.revoke_api_key(owner, acme, key_id)
        check("the owner revokes it by its public id", revoked is not None)

        again = Request(
            method="GET", path="/", headers={"authorization": f"Bearer {raw_key}"}
        )
        try:
            await auth(again, _echo)
            refused_status = 0
        except HTTPException as exc:
            refused_status = exc.status_code
        check(
            "a revoked key is refused on the next request",
            refused_status == 401,
            str(refused_status),
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {ORG_API_KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    model_shape()
    nothing_imports_the_model()
    asyncio.run(minted_and_revoked())
    return finish()


if __name__ == "__main__":
    run_main(main)
