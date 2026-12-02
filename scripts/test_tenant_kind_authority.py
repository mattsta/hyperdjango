"""One typed tenant fact, read by the ORM and by the organization readers alike.

What was wrong
--------------
``TenantRef`` carried a free-text ``tenant_type``, and two different things were
written into it. The organization readers treated it as a TYPE: ``"org"`` meant
"this id names an organization", and ``current_org_ref`` /``request_org_id``
handed that id to the rate limiter, the meter, the principal and every
organization guard. ``make_subdomain_resolver`` wrote a NAME into it: the
subdomain slug the request arrived on.

So a deployment resolving tenants by subdomain, serving a customer who had
registered the subdomain ``org``, produced ``TenantRef(tenant_id=91,
tenant_type="org")`` — and every organization reader accepted 91, a row id from
the tenancy layer's table, as a row id from the organizations layer's. Two
tables, one number, no error.

The second half was a disagreement rather than a confusion. A request scoped to
a tenant of some other kind still had an organization answered for it, from the
session, so the rows came from one scope while throttling, billing and
attribution named another.

Why it mattered
---------------
Both shapes end with one party's identifier deciding what happens to another
party's data, and neither raises anything: the ids are integers and every
lookup succeeds.

What this proves
----------------
  * the finding's exact scenario — subdomain ``org``, a plain tenant id — no
    longer resolves to an organization on any reader;
  * the slug survives, in the field where a name belongs;
  * a deployment whose subdomains DO name organizations says so once, at the
    resolver, and gets organizations;
  * a legitimate organization tenant still resolves on both readers and still
    scopes an organization-scoped query;
  * a model that declares which kind owns its rows is refused, not silently
    filtered, under a context of another kind;
  * the refusal is typed, names both kinds, and carries a status the unified
    error contract already defines.

Reverting the fix — writing the slug back into the kind field — makes the
first group return the tenancy-table id as an organization id.

Run:  uv run hyper-test tenant_kind_authority
"""

# hyper-test: unit

import asyncio

from hyperdjango.auth.user import SessionUser
from hyperdjango.exceptions import exception_to_response
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.orgs.context import org_context
from hyperdjango.tenancy import (
    TenantKind,
    TenantKindMismatch,
    TenantMixin,
    TenantStatus,
    TenantVerifier,
    current_org_ref,
    make_subdomain_resolver,
    request_org_id,
    tenant_context,
)
from hyperdjango.testkit import check, finish, run_main

ACME_ORG_ID = 11
SUBDOMAIN_TENANT_ID = 91


class OrgScopedInvoice(TenantMixin, TimestampMixin, Model):
    """A model whose ``tenant_id`` holds organization ids, and says so."""

    class Meta:
        table = "test_tk_invoices"

    tenant_kind = TenantKind.ORGANIZATION

    id: int = Field(primary_key=True, auto=True)
    amount: int = Field(default=0)


class UnclassifiedNote(TenantMixin, TimestampMixin, Model):
    """A model scoped by whatever tenant is active, claiming nothing."""

    class Meta:
        table = "test_tk_notes"

    id: int = Field(primary_key=True, auto=True)
    body: str = Field(default="")


class _Request:
    """A request carrying only the typed attributes the readers touch."""

    api_principal = None

    def __init__(self, *, host: str = "", active_org_id: int | None = ACME_ORG_ID):
        self.headers = {"host": host} if host else {}
        self.path = "/api/invoices"
        self.user = SessionUser(
            {
                "user_id": 7,
                "id": 7,
                "username": "member",
                "orgs": [
                    {
                        "id": ACME_ORG_ID,
                        "slug": "acme",
                        "name": "Acme",
                        "default": True,
                        "roles": ["admin"],
                    }
                ],
                "active_org_id": active_org_id,
                "org_roles": ["admin"],
                "org_permissions": [],
            }
        )


def _subdomain_ref(host: str, kind: TenantKind = TenantKind.TENANT):
    """Resolve a host through the subdomain resolver the finding used.

    Verified by a trusted-proxy verifier whose status source answers without a
    database: this file is about which KIND the resolved id carries.
    """
    lookup = {"org": SUBDOMAIN_TENANT_ID, "acme": 55}

    async def by_slug(slug: str) -> int | None:
        return lookup.get(slug)

    async def always_active(tenant_id: int) -> TenantStatus:
        return TenantStatus.ACTIVE

    resolver = make_subdomain_resolver(
        by_slug,
        TenantVerifier(trusted_proxy=True, status=always_active, kind=kind),
    )
    return asyncio.run(resolver.resolve(_Request(host=host)))


def test_a_subdomain_named_org_is_not_an_organization() -> None:
    ref = _subdomain_ref("org.example.com")
    check(
        "the subdomain still resolves the tenant it names",
        ref is not None and ref.tenant_id == SUBDOMAIN_TENANT_ID,
        repr(ref),
    )
    check(
        "and it is a plain tenant, not an organization",
        ref.kind is TenantKind.TENANT and not ref.is_organization,
        repr(ref),
    )
    check(
        "the slug is kept, in the field a name belongs in",
        ref.slug == "org",
        repr(ref),
    )

    request = _Request()
    with tenant_context(ref.tenant_id, kind=ref.kind, slug=ref.slug):
        check(
            "no organization reader sees an organization",
            current_org_ref() is None,
            "a tenancy-table id was read as an organizations-table id",
        )
        raised = None
        try:
            answered = request_org_id(request)
        except TenantKindMismatch as exc:
            raised = exc
            answered = None
        check(
            "and none answers with the tenancy-table id",
            answered != SUBDOMAIN_TENANT_ID,
            f"request_org_id answered {answered}",
        )
        check(
            "the two readers disagreeing is refused, not decided",
            raised is not None,
            f"request_org_id answered {answered} instead of refusing",
        )
        check(
            "the refusal names the kind wanted and the kind in force",
            raised is not None
            and raised.expected is TenantKind.ORGANIZATION
            and raised.actual is TenantKind.TENANT,
            repr(raised),
        )
        response = exception_to_response(raised)
        check(
            "and it reaches the wire in the unified error shape",
            response.status == 409
            and b'"status":409' in response.body
            and b"tenant kind mismatch" in response.body,
            f"{response.status} {response.body[:200]!r}",
        )


def test_a_request_with_no_organization_at_all_is_not_refused() -> None:
    """A caller with no organization has nothing to disagree with."""
    ref = _subdomain_ref("org.example.com")
    request = _Request(active_org_id=None)
    with tenant_context(ref.tenant_id, kind=ref.kind, slug=ref.slug):
        check(
            "no organization on either side answers None, not an error",
            request_org_id(request) is None,
        )


def test_a_deployment_can_say_its_subdomains_name_organizations() -> None:
    """The kind is the deployment's statement, made once, at the resolver."""
    ref = _subdomain_ref("acme.example.com", kind=TenantKind.ORGANIZATION)
    check(
        "the resolver's declared kind is what the reference carries",
        ref is not None and ref.is_organization,
        repr(ref),
    )
    check("and the slug is still the slug", ref.slug == "acme", repr(ref))
    with tenant_context(ref.tenant_id, kind=ref.kind, slug=ref.slug):
        check(
            "so the organization readers accept it",
            current_org_ref() is not None
            and current_org_ref().tenant_id == ref.tenant_id,
        )


def test_a_real_organization_resolves_on_both_readers() -> None:
    request = _Request()
    with org_context(ACME_ORG_ID) as ref:
        check("the context is an organization", ref.is_organization, repr(ref))
        check(
            "current_org_ref names it",
            current_org_ref() is not None
            and current_org_ref().tenant_id == ACME_ORG_ID,
        )
        check(
            "request_org_id names the same one", request_org_id(request) == ACME_ORG_ID
        )
        compiled = OrgScopedInvoice.objects.to_sql()
        check(
            "and an organization-scoped query is filtered by it",
            '"tenant_id" = $1' in compiled.sql and compiled.params == [ACME_ORG_ID],
            f"{compiled.sql} {compiled.params}",
        )


def test_the_orm_refuses_a_context_of_the_wrong_kind() -> None:
    """A declared model filtered by another table's ids is refused."""
    with tenant_context(SUBDOMAIN_TENANT_ID, kind=TenantKind.TENANT):
        raised = None
        rows_sql = None
        try:
            rows_sql = OrgScopedInvoice.objects.to_sql().sql
        except TenantKindMismatch as exc:
            raised = exc
        check(
            "an organization-scoped model is not filtered by a plain tenant id",
            raised is not None,
            f"compiled anyway: {rows_sql}",
        )
        check(
            "and the refusal says which kind it needed",
            raised is not None
            and raised.expected is TenantKind.ORGANIZATION
            and raised.actual is TenantKind.TENANT,
            repr(raised),
        )

        # A model that claims nothing is scoped by whatever is active, which is
        # the contract every undeclared model has always had.
        compiled = UnclassifiedNote.objects.to_sql()
        check(
            "a model that declares no kind is still scoped, not refused",
            '"tenant_id" = $1' in compiled.sql
            and compiled.params == [SUBDOMAIN_TENANT_ID],
            f"{compiled.sql} {compiled.params}",
        )


def test_an_unrecognised_kind_cannot_be_invented() -> None:
    """The kind field is closed — a slug can no longer be written into it."""
    raised = None
    try:
        tenant_context(1, kind="acme").__enter__()
    except ValueError as exc:
        raised = exc
    check(
        "a free-text label is refused as a kind",
        raised is not None,
        "an unrecognised kind became a context",
    )


def main() -> bool:
    test_a_subdomain_named_org_is_not_an_organization()
    test_a_request_with_no_organization_at_all_is_not_refused()
    test_a_deployment_can_say_its_subdomains_name_organizations()
    test_a_real_organization_resolves_on_both_readers()
    test_the_orm_refuses_a_context_of_the_wrong_kind()
    test_an_unrecognised_kind_cannot_be_invented()
    return finish()


if __name__ == "__main__":
    run_main(main)
