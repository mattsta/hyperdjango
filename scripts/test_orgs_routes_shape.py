# hyper-test: db_isolated
"""What the organization JSON API costs, documents and discloses.

Three defects in the mounted router, each with an outcome a caller can see.

**The roster cost grew with the organization.** ``GET /orgs/{slug}/members``
loaded every membership row and then asked, once per row, for that member's
roles — and that question was itself two queries. Fifty members cost a hundred
and two statements and ten milliseconds, on the surface an administrator hits
most, holding a pooled connection for the whole fan-out, with no pagination to
bound it. The roles are now read for the whole page in one pair of statements
and the page is a keyset page, so the cost is set by the page size and not by
how large the organization has grown. The checks below count statements at the
``Database`` boundary for a one-member organization and a sixty-member one and
require the same number.

**The document described nothing.** Every body was parsed by hand, so the
platform's OpenAPI generator had no serializer to read and described every
request and every response as ``{"type": "object"}`` — a document that gives a
consumer the path and a summary sentence and nothing else. And a body that
failed those hand-rolled checks produced a flat sentence naming whichever
field was looked at first, where every other validating surface in the
platform emits a per-field ``errors`` map. The checks require real schemas in
the document and the unified ``{"detail","status","errors"}`` shape on refusal.

**Creation was a slug directory.** ``POST /orgs/`` answered "taken" and
"unusable" differently, and both messages named the slug, so anyone allowed to
reach the route could walk it and learn which organizations exist — under
invite-only signup, where the customer list is the thing being protected, that
is the customer list. Both now get one identical answer that names neither the
slug nor the reason. The membership-cap refusal is deliberately NOT folded in:
it is the same answer for every slug, so it discloses nothing, and it is the
reason the caller actually needs.

Reverting any one of the three fails the checks about it: the statement counts
diverge with the member count, the document goes back to bare objects and the
refusal to a flat sentence, and the two creation refusals stop matching.

Run: uv run hyper-test orgs_routes_shape
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.openapi import generate_openapi
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import (
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.plans import Plan, PlanRegistry, invalidate_plan_cache
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.resolver import make_org_resolver
from hyperdjango.orgs.routes import orgs_router
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.orgs.session import (
    install_session_enrichment,
    uninstall_session_enrichment,
)
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey
from hyperdjango.tenancy import TenantMiddleware
from hyperdjango.tenantref import TenantKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_shape_test_keys"
METER = "orgs_shape_requests"

# Both apps leave require_org False so a user with no membership can still
# reach POST /orgs/ to make their first one — which is exactly the caller the
# disclosure checks care about.
OPEN_POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    allow_switch=True,
)
INVITE_POLICY = OrgPolicy(
    direct_add=True,
    membership=MembershipMode.MULTI,
    signup=SignupMode.INVITE,
    require_org=False,
    allow_switch=True,
)

# Large enough that the roster spans more than one page (the router's page size
# is 50), so paging is exercised and not merely configured.
BIG_ORG_MEMBERS = 60


class CountingDatabase(Database):
    """A pool that tallies the statements one request issues.

    Every query method the ORM reaches for is counted, so the number below is
    what the request actually asked PostgreSQL for — not an inference from the
    code.
    """

    n: int = 0
    recording: bool = False

    @classmethod
    def reset(cls) -> None:
        cls.n = 0

    @classmethod
    def _tally(cls) -> None:
        if cls.recording:
            cls.n += 1

    async def query(self, sql, *args, **kwargs):
        CountingDatabase._tally()
        return await super().query(sql, *args, **kwargs)

    async def query_one(self, sql, *args, **kwargs):
        CountingDatabase._tally()
        return await super().query_one(sql, *args, **kwargs)

    async def query_val(self, sql, *args, **kwargs):
        CountingDatabase._tally()
        return await super().query_val(sql, *args, **kwargs)

    async def query_tuples(self, sql, *args, **kwargs):
        CountingDatabase._tally()
        return await super().query_tuples(sql, *args, **kwargs)

    async def query_json(self, sql, *args, **kwargs):
        CountingDatabase._tally()
        return await super().query_json(sql, *args, **kwargs)

    async def execute(self, sql, *args, **kwargs):
        CountingDatabase._tally()
        return await super().execute(sql, *args, **kwargs)


class ShapeKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete organization key model for this suite."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-shape-test-secret-0123456789", version=1)]
        key_display_prefix = "sk_shape_"

    id: int = Field(primary_key=True, auto=True)


def build_app(
    service: OrgService, policy: OrgPolicy, secret: str, **router_kwargs
) -> tuple[HyperApp, SessionAuth]:
    """An application wired the way an organization-aware product is."""
    # debug=False: the debug traceback page bypasses the registered exception
    # statuses, and these checks are about what a production caller receives.
    app = HyperApp(title="orgs-shape-fixture", debug=False)
    auth = SessionAuth(secret=secret)
    app.use(auth)
    app.use(TenantMiddleware(resolve_tenant=make_org_resolver(policy)))

    @app.post("/_login")
    async def login(request):
        """Establish a session for the named user."""
        body = await request.json()
        user = (
            await User.objects.using(service.db)
            .filter(username=body["username"])
            .first()
        )
        session = await build_session_data(
            user.id, service.db, id=user.id, username=user.username
        )
        response = Response.json({"user_id": user.id})
        auth.login(response, session, request)
        return response

    app.router.include("", orgs_router(service, **router_kwargs))
    return app, auth


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username, email=f"{username}@example.test", password_hash="x"
    )


def statements_for(
    client: TestClient, path: str, slug: str
) -> tuple[int, dict[str, object]]:
    """Statement count and body for one GET, with the pool warm."""
    headers = {"x-org-id": slug}
    client.get(path, headers=headers)  # warm caches so the count is steady state
    CountingDatabase.reset()
    CountingDatabase.recording = True
    resp = client.get(path, headers=headers)
    CountingDatabase.recording = False
    return CountingDatabase.n, resp.json()


def declared_schemas(spec: dict[str, object]) -> tuple[list[str], list[str]]:
    """Operations whose declared body is an unconstrained object.

    Returns (bare requests, bare responses). An operation that reads no body —
    ``POST /orgs/{slug}/switch`` is the layer's one — carries no ``requestBody``
    at all, which is how OpenAPI spells that; there is nothing declared to be
    bare, so it is not counted.
    """
    bare_requests: list[str] = []
    bare_responses: list[str] = []
    for path, operations in sorted(spec["paths"].items()):
        # The fixture's own login route is not part of the layer's surface.
        if not path.startswith(("/orgs", "/invites")):
            continue
        for method, operation in sorted(operations.items()):
            body = operation.get("requestBody")
            if body is not None and body["required"]:
                schema = body["content"]["application/json"]["schema"]
                if "$ref" not in schema and "properties" not in schema:
                    bare_requests.append(f"{method.upper()} {path}")
            for code, response in operation.get("responses", {}).items():
                content = response.get("content")
                if content is None:
                    continue
                schema = content["application/json"]["schema"]
                if "$ref" not in schema and "properties" not in schema:
                    bare_responses.append(f"{method.upper()} {path} {code}")
    return bare_requests, bare_responses


async def run_tests() -> None:
    db = CountingDatabase(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    install_session_enrichment(OPEN_POLICY)
    register_org_requirements()

    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await create_table_for_model(ShapeKey, db=db)
        await ensure_org_roles(db)
        await engine.define_meter(
            METER, [DimensionSpec("requests", "counter", "req", "sum")]
        )
        invalidate_plan_cache()

        registry = PlanRegistry()
        registry.register(Plan(name="team", seats=0, entitlements=frozenset()))
        service = OrgService(
            db, OPEN_POLICY, registry=registry, engine=engine, api_key_model=ShapeKey
        )
        app, _auth = build_app(
            service,
            OPEN_POLICY,
            "orgs-shape-session-secret-0123456789",
            api_key_model=ShapeKey,
            engine=engine,
        )

        owner = await make_user("shape-owner")
        client = TestClient(app)
        client.post("/_login", json={"username": owner.username})

        client.post("/orgs/", json={"slug": "shape-small"})
        client.post("/orgs/", json={"slug": "shape-big"})
        client.post("/_login", json={"username": owner.username})

        big_org = await Organization.objects.using(db).filter(slug="shape-big").first()

        members: list[User] = []
        for index in range(BIG_ORG_MEMBERS - 1):
            member = await make_user(f"shape-m{index:03d}")
            members.append(member)
            await service.add_member(owner, big_org, member.id, roles=("member",))

        print("\n── the roster costs the same whatever the organization's size ──")
        small_count, small_body = statements_for(
            client, "/orgs/shape-small/members", "shape-small"
        )
        big_count, big_body = statements_for(
            client, "/orgs/shape-big/members", "shape-big"
        )
        check(
            "the one-member roster answers",
            len(small_body["results"]) == 1
            and small_body["results"][0]["user_id"] == owner.id,
            str(small_body),
        )
        check(
            "the large roster answers one full page, not the whole organization",
            len(big_body["results"]) == 50,
            str(len(big_body["results"])),
        )
        check(
            f"the same statement count serves 1 member and {BIG_ORG_MEMBERS} "
            f"({small_count} vs {big_count})",
            small_count == big_count,
            f"{big_count - small_count} extra statements for "
            f"{BIG_ORG_MEMBERS - 1} extra members",
        )
        check(
            "and that count is a handful, not a fan-out",
            big_count <= 8,
            f"{big_count} statements for one roster page",
        )

        print("\n── the roster is a keyset page that can be walked ──")
        check(
            "a roster larger than one page offers the next one",
            big_body["next_cursor"] is not None,
            str(big_body["next_cursor"]),
        )
        second = client.get(
            f"/orgs/shape-big/members?cursor={big_body['next_cursor']}",
            headers={"x-org-id": "shape-big"},
        ).json()
        check(
            "the next page holds the remaining members",
            len(second["results"]) == BIG_ORG_MEMBERS - 50,
            str(len(second["results"])),
        )
        first_ids = [row["user_id"] for row in big_body["results"]]
        second_ids = [row["user_id"] for row in second["results"]]
        check(
            "the two pages are disjoint and cover every member",
            sorted(first_ids + second_ids)
            == sorted([owner.id] + [m.id for m in members])
            and not set(first_ids) & set(second_ids),
            f"{len(first_ids)} + {len(second_ids)}",
        )
        check(
            "the second page is the last",
            second["next_cursor"] is None,
            str(second["next_cursor"]),
        )

        print("\n── the batched roles agree with what each member holds ──")
        by_user = {row["user_id"]: row["roles"] for row in big_body["results"]}
        check(
            "the owner's roster row carries the owner role",
            by_user[owner.id] == ["owner"],
            str(by_user[owner.id]),
        )
        listed_members = [uid for uid in by_user if uid != owner.id]
        check(
            "every other member carries the role they were added with",
            all(by_user[uid] == ["member"] for uid in listed_members),
            str({uid: by_user[uid] for uid in listed_members[:3]}),
        )

        # A platform role held site-wide AND granted inside the organization is
        # the site's, not the organization's: the roster reports what the
        # organization conferred. (An organization role cannot be held
        # site-wide at all — the checker refuses to write that grant.)
        checker = PermissionChecker(db)
        support = await checker.ensure_group("support")
        await checker.grant_role(members[0].id, support, tenant=None)
        await checker.grant_role(
            members[0].id, support, tenant=TenantKey.org(big_org.id)
        )
        client.post("/_login", json={"username": owner.username})
        _, after = statements_for(client, "/orgs/shape-big/members", "shape-big")
        after_roles = {row["user_id"]: row["roles"] for row in after["results"]}
        check(
            "a role held site-wide is not reported as one the organization gave",
            after_roles[members[0].id] == ["member"],
            str(after_roles[members[0].id]),
        )
        await checker.revoke_role(members[0].id, support, tenant=None)
        await checker.revoke_role(
            members[0].id, support, tenant=TenantKey.org(big_org.id)
        )
        client.post("/_login", json={"username": owner.username})

        print("\n── the document describes the fields ──")
        spec = generate_openapi(app)
        bare_requests, bare_responses = declared_schemas(spec)
        check(
            "no organization route declares an unconstrained request body",
            not bare_requests,
            str(bare_requests),
        )
        check(
            "no organization route returns an unconstrained response body",
            not bare_responses,
            str(bare_responses),
        )
        components = spec["components"]["schemas"]
        # A document that declares no components at all is the failure these
        # checks are about, so every lookup degrades to an empty schema rather
        # than aborting the file before the checks get to report it.
        create_body = components.get("OrgCreateRequestInput", {})
        create_props = create_body.get("properties", {})
        check(
            "POST /orgs/ says which fields it wants and which are required",
            set(create_props) == {"slug", "name", "plan"}
            and create_body.get("required") == ["slug"],
            str(create_body) or str(sorted(components)),
        )
        check(
            "and it carries the slug's length bounds",
            create_props.get("slug", {}).get("maxLength")
            == 63,  # Organization.slug: a DNS label
            str(create_props.get("slug")),
        )
        page_props = components.get("RosterPageSerializerOutput", {}).get(
            "properties", {}
        )
        check(
            "the roster response documents the page envelope and its rows",
            set(page_props) == {"org_id", "results", "next_cursor"}
            and page_props.get("results", {})
            .get("items", {})
            .get("$ref", "")
            .endswith("RosterEntrySerializerOutput"),
            str(page_props),
        )
        key_props = components.get("APIKeyCreatedSerializerOutput", {}).get(
            "properties", {}
        )
        check(
            "the minted-key response documents the secret and never the hash",
            "key" in key_props and "key_hash" not in key_props,
            str(sorted(key_props)),
        )

        print("\n── a bad body is refused per field, in the unified shape ──")
        resp = client.post("/orgs/", json={"name": "No slug here"})
        body = resp.json()
        check(
            "a missing required field is a 400",
            resp.status == 400,
            f"{resp.status} {resp.text()}",
        )
        check(
            "the refusal carries detail, status and a per-field errors map",
            set(body) == {"detail", "status", "errors"}
            and body["status"] == 400
            and "slug" in body.get("errors", {}),
            resp.text(),
        )
        resp = client.post(
            "/orgs/shape-small/members",
            json={"user_id": owner.id, "roles": "admin"},
            headers={"x-org-id": "shape-small"},
        )
        body = resp.json()
        check(
            "a field of the wrong shape names itself in errors",
            resp.status == 400 and "roles" in body.get("errors", {}),
            f"{resp.status} {resp.text()}",
        )
        resp = client.put(
            "/orgs/shape-small/plan",
            json={"plan": "no-such-plan"},
            headers={"x-org-id": "shape-small"},
        )
        body = resp.json()
        check(
            "a plan the application never declared is a bad field, not a 500",
            resp.status == 400 and "plan" in body.get("errors", {}),
            f"{resp.status} {resp.text()}",
        )

        print("\n── creation never says which organizations exist ──")
        gated = OrgService(db, INVITE_POLICY, registry=registry)
        gated_app, _gated_auth = build_app(
            gated, INVITE_POLICY, "orgs-shape-gated-secret-0123456789"
        )

        stranger = await make_user("shape-stranger")
        founder = await make_user("shape-founder")
        await checker.grant_user_perm(founder.id, "create", "organization")

        outside = TestClient(gated_app)
        outside.post("/_login", json={"username": stranger.username})
        taken = outside.post("/orgs/", json={"slug": "shape-small"})
        free = outside.post("/orgs/", json={"slug": "shape-nobody-has-this"})
        check(
            "a caller who may not create learns nothing from a taken slug",
            (taken.status, taken.json()) == (free.status, free.json()),
            f"taken={taken.status} {taken.text()} free={free.status} {free.text()}",
        )
        check(
            "and that answer is the authorization refusal, decided first",
            taken.status == 403,
            f"{taken.status} {taken.text()}",
        )
        unusable = outside.post("/orgs/", json={"slug": "!!!"})
        check(
            "an unusable slug gets the same refusal from the same caller",
            (unusable.status, unusable.json()) == (taken.status, taken.json()),
            f"{unusable.status} {unusable.text()}",
        )

        inside = TestClient(gated_app)
        inside.post("/_login", json={"username": founder.username})
        taken = inside.post("/orgs/", json={"slug": "shape-small"})
        unusable = inside.post("/orgs/", json={"slug": "!!!"})
        check(
            "a caller who MAY create cannot tell taken from unusable either",
            (taken.status, taken.json()) == (unusable.status, unusable.json()),
            f"taken={taken.status} {taken.text()} "
            f"unusable={unusable.status} {unusable.text()}",
        )
        check(
            "and neither answer repeats the slug back",
            "shape-small" not in taken.text(),
            taken.text(),
        )
        check(
            "the refusal is the unified shape, naming the slug field",
            taken.status == 400
            and set(taken.json()) == {"detail", "status", "errors"}
            and "slug" in taken.json().get("errors", {}),
            taken.text(),
        )
        made = inside.post("/orgs/", json={"slug": "shape-founded"})
        check(
            "a slug that IS available still creates the organization",
            made.status == 201 and made.json()["slug"] == "shape-founded",
            f"{made.status} {made.text()}",
        )
    finally:
        uninstall_session_enrichment()
        invalidate_plan_cache()
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
