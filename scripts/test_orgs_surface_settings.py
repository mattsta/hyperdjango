"""Organization settings are readable by members, and public metadata is its
own column.

What was wrong. ``PATCH /orgs/{slug}/settings`` existed and nothing read the
settings back: ``GET /orgs/{slug}`` rendered none and there was no GET for
them, so a client saw its own configuration only in the response of a write.
And the one ``settings`` map was all there was, so an application wanting to
show non-members anything about an organization (a logo, a tagline) had either
to expose the private map or keep a parallel table.

What the fix is. ``Organization.public_metadata`` is a JSONB column of its
own, held to the same declared constraints as ``settings``. ``GET
/orgs/{slug}/settings`` returns both maps to a member holding
``organization.view`` (``OrgService.organization_settings``); a key needs the
``orgs.settings`` scope. The PATCH takes either map. ``OrgService.
public_profile(slug)`` is the public read — slug, name, public metadata, never
settings. Neither map rides a session: every membership read defers both
columns (``ORG_BLOB_COLUMNS``).

What this proves: a member reads back both maps; a stranger gets the 404 every
unseen organization gets; a read-scoped key is refused and a settings-scoped
key served; the public profile carries the public map and not the private
one; a login issues no statement naming either column and its session holds
neither value; a refused patch (NaN, NUL) leaves both columns unchanged.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path

from hyperdjango.auth.sessions import build_session_data
from hyperdjango.native import fast_json_dumps
from hyperdjango.orgs.models import Organization
from hyperdjango.orgs.policy import OrgPolicy
from hyperdjango.orgs.service import OrgPublicProfile, OrgValidationError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _orgs_surface_app import (  # noqa: E402
    Statements,
    build_surface,
    close_database,
    make_user,
    open_database,
)

from hyperdjango import performance as perf_module  # noqa: E402

DB_URL = isolated_database_url()
POLICY = OrgPolicy(require_org=False, direct_add=True)


async def run_tests() -> None:
    db = await open_database(DB_URL)
    try:
        surface = build_surface(db, POLICY)
        service = surface.service
        owner = await make_user("set-owner")
        member = await make_user("set-member")
        stranger = await make_user("set-stranger")
        org = await service.create_org(owner, "configured", "Configured")
        await service.add_member(owner, org, member)
        await service.create_org(stranger, "elsewhere", "Elsewhere")

        print("\n── Both maps are written and read back ──")
        owner_client = surface.client(owner.username)
        resp = owner_client.patch(
            "/api/orgs/configured/settings",
            json={
                "settings": {"theme": "dark", "billing_email": "ops@x.test"},
                "public_metadata": {"tagline": "We build things"},
            },
        )
        check(
            "the PATCH writes both maps",
            resp.status == 200
            and resp.json()["settings"]["theme"] == "dark"
            and resp.json()["public_metadata"] == {"tagline": "We build things"},
            f"{resp.status} {resp.text()}",
        )
        member_client = surface.client(member.username)
        resp = member_client.get("/api/orgs/configured/settings")
        check(
            "a member reads both maps back",
            resp.status == 200
            and resp.json()["settings"]
            == {"theme": "dark", "billing_email": "ops@x.test"}
            and resp.json()["public_metadata"] == {"tagline": "We build things"},
            f"{resp.status} {resp.text()}",
        )
        resp = surface.client(stranger.username).get("/api/orgs/configured/settings")
        check("a stranger gets the unseen-organization 404", resp.status == 404)

        print("\n── Keys need the settings scope ──")
        _k, read_key = await service.create_api_key(
            owner, org, name="dash", scopes="orgs.read"
        )
        _k, conf_key = await service.create_api_key(
            owner, org, name="conf", scopes="orgs.settings"
        )
        resp = surface.key_client(read_key).get("/api/orgs/configured/settings")
        check("a read-scoped key is refused", resp.status == 403, str(resp.status))
        resp = surface.key_client(conf_key).get("/api/orgs/configured/settings")
        check("a settings-scoped key is served", resp.status == 200, resp.text())

        print("\n── The public read carries the public map only ──")
        profile = await service.public_profile("configured")
        check(
            "public_profile names the organization and its public metadata",
            isinstance(profile, OrgPublicProfile)
            and profile.slug == "configured"
            and profile.public_metadata == {"tagline": "We build things"},
            str(profile),
        )
        check(
            "…and has no field that could carry settings",
            set(OrgPublicProfile.__slots__)
            == {"id", "slug", "name", "public_metadata"},
        )
        check(
            "a slug no organization holds is None",
            await service.public_profile("nope") is None,
        )

        print("\n── Neither map rides a session ──")
        counter = Statements()
        perf_module._perf_middleware = counter
        try:
            session = await build_session_data(
                member.id, db, id=member.id, username=member.username
            )
        finally:
            perf_module._perf_middleware = None
        naming = [
            sql
            for sql in counter.sql
            if "public_metadata" in sql or ".settings" in sql or '"settings"' in sql
        ]
        check(
            "a login issues no statement reading either map", naming == [], str(naming)
        )
        wire = fast_json_dumps(session)
        check(
            "the session holds neither map's values",
            b"We build things" not in wire and b"ops@x.test" not in wire,
        )

        print("\n── A refused patch leaves both columns as they were ──")
        refused = ""
        try:
            await service.update_settings(
                owner, org, public_metadata={"score": float("nan")}
            )
        except OrgValidationError as exc:
            refused = str(exc)
        check(
            "a NaN public value is refused naming the key", "score" in refused, refused
        )
        resp = owner_client.patch(
            "/api/orgs/configured/settings",
            json={"public_metadata": {"motto": "a\u0000b"}},
        )
        check("a NUL public value is a 400", resp.status == 400, resp.text())
        row = await Organization.objects.using(db).filter(id=org.id).first()
        check(
            "both columns are unchanged",
            row.public_metadata == {"tagline": "We build things"}
            and row.settings == {"theme": "dark", "billing_email": "ops@x.test"},
            f"{row.public_metadata} {row.settings}",
        )
        resp = owner_client.patch("/api/orgs/configured/settings", json={})
        check("a body naming neither map is a 400", resp.status == 400, resp.text())
        surface.close()
    finally:
        await close_database(db)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
