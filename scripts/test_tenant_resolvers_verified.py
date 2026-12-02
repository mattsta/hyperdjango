"""A tenant a client names is a claim, and a claim is verified before it scopes.

What was wrong
--------------
``resolve_from_header`` (``X-Tenant-ID``) and ``resolve_from_url``
(``/t/{id}/``) turned whatever id the client sent into the request's tenant
context. Nothing asked whether the tenant existed, whether it was suspended, or
whether the caller belonged to it — and ``TenantQuerySet`` scopes every read by
that context while the ``pre_save`` hook forces every write into it. Any
authenticated client read and wrote any tenant's rows by changing one header.
``Tenant.is_active`` was never read by any resolver, so a suspended tenant kept
serving. The URL resolver parsed with ``int()``, which reads ``" +1"`` and
digits from other scripts as numbers. ``get_tenant_hierarchy``'s recursive
query had no cycle clause and no depth bound, and nothing stopped a parent
chain from becoming a cycle — a two-tenant cycle held a connection until the
statement timeout. ``Tenant.slug`` was unique but case-sensitive, so ``Acme``
and ``acme`` could both exist, while hosts are case-insensitive; reserved host
names were not refused. The raw-SQL tenant helpers returned no filter at all
when no tenant was active, where the ORM fails closed.

Why it mattered
---------------
The tenant is the boundary between customers. A resolver that believes the
client makes the boundary a suggestion.

What this proves
----------------
  * a resolver with no way to verify membership is refused at construction,
    and one that trusts a proxy says so by name;
  * a member's header or URL claim scopes the request to that tenant, reads
    only its rows and writes only into it;
  * a claim for a tenant the caller does not belong to, for one that does not
    exist, for a suspended one, or that does not parse, is a 403 with the
    unified error body — and the handler never runs, so no row of that tenant
    is read or written;
  * membership is refused before the status source is asked, and a fresh
    status answer is reused, so the common case costs no database read;
  * suspension is read from the timeline and takes effect, and lifting it
    restores service;
  * the user resolver refuses a suspended tenant's users; the subdomain
    resolver lower-cases the host and refuses an unknown slug;
  * a parent cycle written behind the checks' back makes the hierarchy read
    fail promptly instead of spinning, and every cycle-creating write through
    the model — including two racing ones — is refused;
  * ``Acme`` beside ``acme`` is refused, as are reserved slugs, by the model
    and by the table;
  * the raw-SQL tenant helpers fail closed under ``TENANT_STRICT``.

Run: uv run hyper-test tenant_resolvers_verified
"""

# hyper-test: db_isolated

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango.auth.user import SessionUser
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.exceptions import HTTPException, exception_to_response
from hyperdjango.hierarchy import HierarchyCycleError
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, acyclic_guard, create_table_for_model
from hyperdjango.response import Response
from hyperdjango.tenancy import (
    Tenant,
    TenantConfigurationError,
    TenantHierarchyError,
    TenantMiddleware,
    TenantMixin,
    TenantResolutionError,
    TenantStatus,
    TenantVerifier,
    TenantWriteRefused,
    get_tenant,
    get_tenant_hierarchy,
    inject_tenant_condition,
    make_header_resolver,
    make_subdomain_resolver,
    make_url_resolver,
    make_user_resolver,
    parse_tenant_claim,
    reactivate_tenant,
    session_tenant_membership,
    set_tenant_parent,
    suspend_tenant,
    tenant_context,
    tenant_table_status,
    tenant_where_suffix,
)
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.timeline import StatusEvent
from hyperdjango.validation.core.validator import ValidationErrors

DB_URL = isolated_database_url()

NOWHERE = 987_654_321


class VerifiedNote(TenantMixin, TimestampMixin, Model):
    """A tenant-owned row the handlers read and write."""

    class Meta:
        table = "trv_notes"

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")


@dataclass(slots=True)
class FakeRequest:
    """The attributes TenantMiddleware and the resolvers read."""

    user: SessionUser | None = None
    headers: dict[str, str] = field(default_factory=dict)
    path: str = "/notes"
    api_principal: None = None


@dataclass(slots=True)
class Tenants:
    acme: int
    globex: int
    frozen: int


def member(*tenant_ids: int, own: int | None = None) -> SessionUser:
    data: dict[str, object] = {
        "id": 7,
        "username": "member",
        "tenant_ids": list(tenant_ids),
    }
    if own is not None:
        data["tenant_id"] = own
    return SessionUser(data)


@dataclass(slots=True)
class Visit:
    """What one request through the middleware did."""

    status: int
    handler_ran: bool
    seen: list[int] = field(default_factory=list)
    body: bytes = b""
    # The handler's writes the ORM refused (TenantWriteRefused): the forged
    # one always, and the plain one too when no tenant context is active.
    refused_writes: int = 0


async def visit(
    middleware: TenantMiddleware, request: FakeRequest, forged: int
) -> Visit:
    """Run one request: the handler reads every note, writes one naming no
    tenant (the context's is stamped on it) and, when ``forged`` is set, tries
    to write one into that tenant as a forged body would."""
    ran: list[bool] = []
    seen: list[int] = []
    refused: list[bool] = []

    async def attempt(note: VerifiedNote) -> None:
        try:
            await note.save()
        except TenantWriteRefused:
            refused.append(True)

    async def handler(req):
        ran.append(True)
        seen.extend(note.tenant_id for note in await VerifiedNote.objects.all())
        await attempt(VerifiedNote(body="written"))
        if forged:
            await attempt(VerifiedNote(body="forged", tenant_id=forged))
        return Response.json({"ok": True})

    try:
        response = await middleware(request, handler)
    except HTTPException as exc:
        refused = exception_to_response(exc)
        return Visit(refused.status, bool(ran), seen, refused.body)
    return Visit(response.status, bool(ran), seen, response.body, len(refused))


async def note_counts() -> dict[int, int]:
    counts: dict[int, int] = {}
    for note in await VerifiedNote.objects.unscoped().all():
        counts[note.tenant_id] = counts.get(note.tenant_id, 0) + 1
    return counts


def assert_refused(label: str, outcome: Visit) -> None:
    check(f"{label}: refused with 403", outcome.status == 403, str(outcome.status))
    check(f"{label}: the handler never ran", not outcome.handler_ran)
    check(
        f"{label}: the refusal is the unified error body",
        b'"status":403' in outcome.body and b'"detail"' in outcome.body,
        repr(outcome.body[:200]),
    )


# ── construction ──────────────────────────────────────────────────────────


def test_construction_refuses_an_unverifiable_resolver() -> None:
    refused = None
    try:
        TenantVerifier()
    except TenantConfigurationError as exc:
        refused = exc
    check("a verifier with no membership check is refused", refused is not None)

    trusted = TenantVerifier(trusted_proxy=True)
    check("trusting a proxy is an explicit, named construction", trusted.trusted_proxy)

    both = None
    try:
        TenantVerifier(membership=session_tenant_membership, trusted_proxy=True)
    except TenantConfigurationError as exc:
        both = exc
    check("membership and trusted_proxy together are refused", both is not None)

    async def async_membership(request, tenant_id):
        return True

    wrong_shape = None
    try:
        TenantVerifier(membership=async_membership)
    except TypeError as exc:
        wrong_shape = exc
    check(
        "a membership check that would need awaiting is refused",
        wrong_shape is not None,
    )

    def sync_status(tenant_id):
        return TenantStatus.ACTIVE

    wrong_status = None
    try:
        TenantVerifier(membership=session_tenant_membership, status=sync_status)
    except TypeError as exc:
        wrong_status = exc
    check("a status source that is not awaitable is refused", wrong_status is not None)


def test_claims_parse_or_are_refused() -> None:
    check("a canonical id parses", parse_tenant_claim("42", source="t") == 42)
    for raw in (
        "",
        "abc",
        "0",
        "007",
        "+1",
        " 1",
        "1 ",
        "-1",
        "1_0",
        "１",
        "²",
        "9" * 20,
    ):
        refused = False
        try:
            parse_tenant_claim(raw, source="t")
        except TenantResolutionError:
            refused = True
        check(f"the claim {raw!r} is refused, never read as a number", refused)


# ── header and URL claims ────────────────────────────────────────────────


async def test_header_claims(tenants: Tenants) -> None:
    middleware = TenantMiddleware(
        resolve_tenant=make_header_resolver(
            TenantVerifier(membership=session_tenant_membership)
        )
    )
    user = member(tenants.acme, tenants.frozen, NOWHERE)

    before = await note_counts()
    outcome = await visit(
        middleware,
        FakeRequest(user=user, headers={"x-tenant-id": str(tenants.acme)}),
        forged=tenants.globex,
    )
    check(
        "a member's header claim is served", outcome.status == 200, str(outcome.status)
    )
    check(
        "it reads only that tenant's rows",
        outcome.seen and set(outcome.seen) == {tenants.acme},
        repr(outcome.seen),
    )
    after = await note_counts()
    check(
        "and its write lands in that tenant, not the one the body forged",
        after.get(tenants.acme, 0) == before.get(tenants.acme, 0) + 1
        and after.get(tenants.globex, 0) == before.get(tenants.globex, 0)
        and outcome.refused_writes == 1,
        f"{before} -> {after}, refused {outcome.refused_writes}",
    )
    check("the context is gone after the request", get_tenant() is None)

    before = await note_counts()
    outcome = await visit(
        middleware,
        FakeRequest(user=user, headers={"x-tenant-id": str(tenants.globex)}),
        forged=tenants.globex,
    )
    assert_refused("a header claim on a tenant the caller is not in", outcome)
    check(
        "no row of that tenant was read or written",
        not outcome.seen and await note_counts() == before,
    )

    for label, headers in (
        ("a tenant that does not exist", {"x-tenant-id": str(NOWHERE)}),
        ("a suspended tenant", {"x-tenant-id": str(tenants.frozen)}),
        ("a malformed claim", {"x-tenant-id": "1 OR 1=1"}),
        ("a fullwidth-digit claim", {"x-tenant-id": "１"}),
    ):
        before = await note_counts()
        outcome = await visit(middleware, FakeRequest(user=user, headers=headers), 0)
        assert_refused(f"a header claim on {label}", outcome)
        check(f"{label}: nothing was written", await note_counts() == before)

    anonymous = await visit(
        middleware, FakeRequest(headers={"x-tenant-id": str(tenants.acme)}), 0
    )
    assert_refused("an anonymous header claim", anonymous)

    before = await note_counts()
    unclaimed = await visit(middleware, FakeRequest(user=user), tenants.globex)
    check(
        "no claim is no tenant: served, a strict tenant query sees nothing, "
        "and neither write — naming no tenant or one of its own — is made",
        unclaimed.status == 200
        and unclaimed.seen == []
        and unclaimed.refused_writes == 2
        and await note_counts() == before,
        f"{unclaimed.status} {unclaimed.seen} refused {unclaimed.refused_writes}",
    )


async def test_url_claims(tenants: Tenants) -> None:
    middleware = TenantMiddleware(
        resolve_tenant=make_url_resolver(
            TenantVerifier(membership=session_tenant_membership)
        )
    )
    user = member(tenants.acme)
    outcome = await visit(
        middleware, FakeRequest(user=user, path=f"/t/{tenants.acme}/notes"), 0
    )
    check(
        "a member's URL claim is served and scoped",
        outcome.status == 200 and set(outcome.seen) == {tenants.acme},
        f"{outcome.status} {outcome.seen}",
    )
    before = await note_counts()
    outcome = await visit(
        middleware, FakeRequest(user=user, path=f"/t/{tenants.globex}/notes"), 0
    )
    assert_refused("a URL claim on a tenant the caller is not in", outcome)
    check("and nothing of it was read or written", await note_counts() == before)
    for path in ("/t//notes", "/t/+1/notes", f"/t/0{tenants.acme}/notes"):
        outcome = await visit(middleware, FakeRequest(user=user, path=path), 0)
        assert_refused(f"the malformed URL claim {path!r}", outcome)


# ── cost shape: membership first, status cached ──────────────────────────


async def test_status_is_asked_once_and_only_for_members(tenants: Tenants) -> None:
    asked: list[int] = []

    async def counting_status(tenant_id: int) -> TenantStatus:
        asked.append(tenant_id)
        return await tenant_table_status(tenant_id)

    resolver = make_header_resolver(
        TenantVerifier(membership=session_tenant_membership, status=counting_status)
    )
    user = member(tenants.acme)
    for _ in range(5):
        ref = await resolver.resolve(
            FakeRequest(user=user, headers={"x-tenant-id": str(tenants.acme)})
        )
        check(
            "a repeated member claim resolves",
            ref is not None and ref.tenant_id == tenants.acme,
        )
    check(
        "the status source was asked once for five requests",
        asked == [tenants.acme],
        repr(asked),
    )
    refused = False
    try:
        await resolver.resolve(
            FakeRequest(user=user, headers={"x-tenant-id": str(tenants.globex)})
        )
    except TenantResolutionError:
        refused = True
    check(
        "a non-member claim is refused without asking the status source",
        refused and asked == [tenants.acme],
        repr(asked),
    )


# ── suspension, trusted proxies, the user and subdomain resolvers ────────


async def test_suspension_is_read_from_the_timeline(tenants: Tenants) -> None:
    resolver = make_header_resolver(
        TenantVerifier(membership=session_tenant_membership)
    )
    user = member(tenants.acme)
    request = FakeRequest(user=user, headers={"x-tenant-id": str(tenants.acme)})
    check("served before suspension", (await resolver.resolve(request)) is not None)

    await suspend_tenant(tenants.acme, actor_id=1, reason="unpaid")
    refused = False
    try:
        await resolver.resolve(request)
    except TenantResolutionError:
        refused = True
    check("refused while the suspension is in force", refused)

    await reactivate_tenant(tenants.acme, actor_id=1, reason="paid")
    check(
        "served again once it is lifted", (await resolver.resolve(request)) is not None
    )


async def test_trusted_proxy(tenants: Tenants) -> None:
    resolver = make_header_resolver(TenantVerifier(trusted_proxy=True))
    ref = await resolver.resolve(
        FakeRequest(headers={"x-tenant-id": str(tenants.globex)})
    )
    check(
        "a trusted proxy's claim is believed without a membership check",
        ref is not None and ref.tenant_id == tenants.globex,
    )
    for label, tid in (("nonexistent", NOWHERE), ("suspended", tenants.frozen)):
        refused = False
        try:
            await resolver.resolve(FakeRequest(headers={"x-tenant-id": str(tid)}))
        except TenantResolutionError:
            refused = True
        check(f"but a {label} tenant is still refused", refused)


async def test_user_resolver(tenants: Tenants) -> None:
    resolver = make_user_resolver()
    ref = await resolver.resolve(FakeRequest(user=member(own=tenants.acme)))
    check(
        "the caller's own tenant resolves",
        ref is not None and ref.tenant_id == tenants.acme,
    )
    refused = False
    try:
        await resolver.resolve(FakeRequest(user=member(own=tenants.frozen)))
    except TenantResolutionError:
        refused = True
    check("a suspended tenant's own users are refused", refused)
    check(
        "a caller with no tenant of their own claims none",
        await resolver.resolve(FakeRequest(user=member())) is None,
    )


async def test_subdomain_resolver(tenants: Tenants) -> None:
    async def lookup(slug: str) -> int | None:
        tenant = await Tenant.objects.filter(slug=slug).first()
        return None if tenant is None else tenant.id

    resolver = make_subdomain_resolver(
        lookup, TenantVerifier(membership=session_tenant_membership)
    )
    user = member(tenants.acme)
    ref = await resolver.resolve(
        FakeRequest(user=user, headers={"host": "ACME.example.com:8443"})
    )
    check(
        "an upper-case host resolves the lower-case slug",
        ref is not None and ref.tenant_id == tenants.acme and ref.slug == "acme",
        repr(ref),
    )
    for host in ("globex.example.com", "nobody.example.com"):
        refused = False
        try:
            await resolver.resolve(FakeRequest(user=user, headers={"host": host}))
        except TenantResolutionError:
            refused = True
        check(f"the host {host} is refused", refused)
    check(
        "a reserved subdomain is the deployment's own host, not a claim",
        await resolver.resolve(
            FakeRequest(user=user, headers={"host": "www.example.com"})
        )
        is None,
    )


# ── hierarchy ─────────────────────────────────────────────────────────────


async def test_hierarchy_cycles(db: Database) -> None:
    root = Tenant(name="Root", slug="h-root")
    await root.save()
    mid = Tenant(name="Mid", slug="h-mid", parent_id=root.id)
    await mid.save()
    leaf = Tenant(name="Leaf", slug="h-leaf", parent_id=mid.id)
    await leaf.save()
    check(
        "an acyclic chain reads leaf to root",
        await get_tenant_hierarchy(db, leaf.id) == [leaf.id, mid.id, root.id],
    )

    refused = None
    try:
        await set_tenant_parent(root.id, leaf.id)
    except HierarchyCycleError as exc:
        refused = exc
    check("set_tenant_parent refuses a write that closes a cycle", refused is not None)
    stored = await Tenant.objects.filter(id=root.id).first()
    check("and the row is unchanged", stored.parent_id is None, repr(stored.parent_id))

    root.parent_id = mid.id
    refused = None
    try:
        await root.save()
    except HierarchyCycleError as exc:
        refused = exc
    check("a plain model save closing a cycle is refused too", refused is not None)

    self_parent = None
    try:
        await db.execute(
            "UPDATE hyper_tenants SET parent_id = id WHERE id = $1", mid.id
        )
    except IntegrityError as exc:
        self_parent = exc
    check("the table refuses a tenant as its own parent", self_parent is not None)

    raw_refused = None
    try:
        await db.execute(
            "UPDATE hyper_tenants SET parent_id = $1 WHERE id = $2", leaf.id, root.id
        )
    except HierarchyCycleError as exc:
        raw_refused = exc
    check("the table refuses a raw write closing a cycle", raw_refused is not None)

    # A cycle written behind every check's back — the table's guard disabled,
    # as a database from before the guard could already hold one.
    guard = acyclic_guard(Tenant).name
    await db.execute(f"ALTER TABLE hyper_tenants DISABLE TRIGGER {guard}")
    await db.execute(
        "UPDATE hyper_tenants SET parent_id = $1 WHERE id = $2", leaf.id, root.id
    )
    await db.execute(f"ALTER TABLE hyper_tenants ENABLE TRIGGER {guard}")
    corrupt = None
    try:
        await get_tenant_hierarchy(db, leaf.id)
    except TenantHierarchyError as exc:
        corrupt = exc
    check(
        "reading a cyclic chain ends with a refusal, not a spinning query",
        corrupt is not None,
    )
    await db.execute("UPDATE hyper_tenants SET parent_id = NULL WHERE id = $1", root.id)


def test_racing_reparents_are_serialized(db: Database) -> None:
    """Two transactions re-parenting A under B and B under A: one is refused.

    The first holds the hierarchy lock across its write and COMMIT; the second
    starts its own check while the first is still open. Without the lock the
    second reads the chain before the first commits, sees no cycle, and both
    commit one.
    """

    async def make() -> tuple[int, int]:
        a = Tenant(name="Race A", slug="race-a")
        await a.save()
        b = Tenant(name="Race B", slug="race-b")
        await b.save()
        return a.id, b.id

    a_id, b_id = asyncio.run(make())
    first_holds = threading.Event()
    outcome: dict[str, BaseException | None] = {}

    def first() -> None:
        async def go() -> None:
            async with db.transaction():
                tenant = await Tenant.objects.filter(id=a_id).first()
                tenant.parent_id = b_id
                await tenant.save()
                first_holds.set()
                await asyncio.sleep(0.3)

        try:
            asyncio.run(go())
            outcome["first"] = None
        # blind-except: whatever this thread raised is the outcome under test,
        # asserted by check() on the main thread
        except BaseException as exc:
            outcome["first"] = exc

    def second() -> None:
        first_holds.wait()

        async def go() -> None:
            await set_tenant_parent(b_id, a_id)

        try:
            asyncio.run(go())
            outcome["second"] = None
        # blind-except: whatever this thread raised is the outcome under test,
        # asserted by check() on the main thread
        except BaseException as exc:
            outcome["second"] = exc

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("the first re-parent commits", outcome.get("first") is None, repr(outcome))
    check(
        "the racing second one is refused",
        isinstance(outcome.get("second"), HierarchyCycleError),
        repr(outcome),
    )

    async def chain() -> list[int]:
        return await get_tenant_hierarchy(db, a_id)

    check("and the committed chain is acyclic", asyncio.run(chain()) == [a_id, b_id])


# ── slugs ─────────────────────────────────────────────────────────────────


async def test_slugs(db: Database) -> None:
    refused = None
    try:
        await Tenant(name="Shouty", slug="ACME").save()
    except IntegrityError as exc:
        refused = exc
    check("ACME beside acme is refused as the same slug", refused is not None)

    for raw in ("Acme", "www", "a_b"):
        by_table = None
        try:
            await db.execute(
                "INSERT INTO hyper_tenants (name, slug) VALUES ($1, $2)", "Raw", raw
            )
        except IntegrityError as exc:
            by_table = exc
        check(
            f"the table refuses the slug {raw!r} from a raw writer",
            by_table is not None,
        )

    for raw in ("www", "Api", "a_b", "-edge"):
        by_model = False
        try:
            Tenant(name="Model", slug=raw)
        except ValidationErrors:
            by_model = True
        check(f"the model refuses the slug {raw!r}", by_model)


# ── raw-SQL helpers ───────────────────────────────────────────────────────


def test_raw_sql_helpers_fail_closed() -> None:
    conditions: list[str] = []
    params: list[int] = []
    with override_setting("TENANT_STRICT", True):
        inject_tenant_condition(VerifiedNote, conditions, params)
        suffix = tenant_where_suffix(VerifiedNote, params)
    check(
        "with no tenant active, strict raw SQL matches nothing",
        conditions == ["1 = 0"] and suffix == " AND 1 = 0" and params == [],
        f"{conditions} {suffix!r} {params}",
    )
    conditions = []
    with override_setting("TENANT_STRICT", False):
        inject_tenant_condition(VerifiedNote, conditions, params)
    check("only an app that opted out of strictness is unfiltered", conditions == [])

    conditions = []
    with tenant_context(5):
        inject_tenant_condition(VerifiedNote, conditions, params, table_alias="n")
    check(
        "a table alias qualifies the column, so a join is not ambiguous",
        conditions == ['"n"."tenant_id" = $1'] and params == [5],
        f"{conditions} {params}",
    )


# ── driver ────────────────────────────────────────────────────────────────


async def setup(db: Database) -> Tenants:
    await create_table_for_model(VerifiedNote, db=db, drop=True)
    await db.execute("DROP TABLE IF EXISTS hyper_tenants CASCADE")
    await create_table_for_model(StatusEvent, db=db, drop=True)
    await create_table_for_model(Tenant, db=db)
    acme = Tenant(name="Acme", slug="acme")
    await acme.save()
    globex = Tenant(name="Globex", slug="globex")
    await globex.save()
    frozen = Tenant(name="Frozen", slug="frozen")
    await frozen.save()
    await suspend_tenant(frozen.id, actor_id=1, reason="fraud")
    for tid in (acme.id, globex.id):
        with tenant_context(tid):
            await VerifiedNote(body="seed").save()
    return Tenants(acme.id, globex.id, frozen.id)


def main() -> bool:
    print("\n── construction and parsing ──")
    test_construction_refuses_an_unverifiable_resolver()
    test_claims_parse_or_are_refused()
    test_raw_sql_helpers_fail_closed()

    db = Database(DB_URL, max_size=6)
    asyncio.run(db.connect())
    set_db(db)
    try:
        tenants = asyncio.run(setup(db))

        async def resolvers() -> None:
            print("\n── header and URL claims ──")
            await test_header_claims(tenants)
            await test_url_claims(tenants)
            print("\n── what verification costs ──")
            await test_status_is_asked_once_and_only_for_members(tenants)
            print("\n── suspension and the other resolvers ──")
            await test_suspension_is_read_from_the_timeline(tenants)
            await test_trusted_proxy(tenants)
            await test_user_resolver(tenants)
            await test_subdomain_resolver(tenants)
            print("\n── hierarchy and slugs ──")
            await test_hierarchy_cycles(db)
            await test_slugs(db)

        asyncio.run(resolvers())
        test_racing_reparents_are_serialized(db)
    finally:

        async def teardown() -> None:
            await db.execute("DROP TABLE IF EXISTS trv_notes CASCADE")
            await db.execute("DROP TABLE IF EXISTS hyper_tenants CASCADE")
            await db.disconnect()

        asyncio.run(teardown())
    return finish()


if __name__ == "__main__":
    run_main(main)
