"""The workspace models say which kind of id their tenant column holds.

``TenantMixin`` carries a ``tenant_id``, and the tenancy layer and the
organizations layer both fill it — with ids from DIFFERENT tables. A query
scoped by one while the column holds the other compares one id space against
another: it looks scoped, it runs, and it returns whatever rows happen to
collide. There is no error for the caller to see.

``tenant_kind`` is the declaration that closes that. A model that says its rows
are organization-owned gets ``TenantKindMismatch`` when the active context is a
plain tenant, instead of a plausible result set. The tenancy layer has supported
the declaration since it became a ClassVar the metaclass understands — and no
shipped model had made it, so the check had nothing to check anywhere in the
platform.

The workspace domain is where it is unambiguously true: every Project, Task and
Comment row belongs to an organization and to nothing else, under a resolver
that only ever produces organization scopes.

This test asserts what a caller gets: with an organization context the query is
scoped by that organization's id, and with a plain tenant context of the same
numeric id the query is refused — naming both kinds — rather than returning the
rows that id happens to match.

Run: uv run hyper-test org_saas_tenant_kind
"""

# hyper-test: unit

from __future__ import annotations

from hyperdjango.tenancy import (
    TenantKind,
    TenantKindMismatch,
    clear_tenant,
    set_tenant,
)
from hyperdjango.testkit import check, finish, run_main
from services.org_saas.models import Comment, Project, Task

_MODELS = (Project, Task, Comment)
_TENANT_ID = 4242


def test_every_workspace_model_declares_its_kind() -> None:
    for model in _MODELS:
        check(
            f"{model.__name__} declares organization scope",
            model.tenant_kind is TenantKind.ORGANIZATION,
            f"got {model.tenant_kind!r}",
        )
        check(
            f"and {model.__name__} grew no column for the declaration",
            "tenant_kind" not in model._meta.fields,
            f"columns={sorted(model._meta.fields)}",
        )


def test_an_organization_context_scopes_the_query() -> None:
    set_tenant(_TENANT_ID, kind=TenantKind.ORGANIZATION)
    try:
        for model in _MODELS:
            compiled = model.objects.to_sql()
            check(
                f"{model.__name__} is filtered by the organization's id",
                _TENANT_ID in compiled.params,
                f"sql={compiled.sql} params={compiled.params}",
            )
    finally:
        clear_tenant()


def test_a_plain_tenant_context_is_refused() -> None:
    """The same number, from the other table, must not silently filter."""
    set_tenant(_TENANT_ID, kind=TenantKind.TENANT)
    try:
        for model in _MODELS:
            refusal = ""
            compiled = None
            try:
                compiled = model.objects.to_sql()
            except TenantKindMismatch as exc:
                refusal = str(exc)
            check(
                f"{model.__name__} refuses to compile under a plain tenant",
                compiled is None,
                f"it compiled: {compiled.sql if compiled else None}",
            )
            check(
                f"and the refusal names both kinds for {model.__name__}",
                "'org'" in refusal and "'tenant'" in refusal,
                f"refusal={refusal!r}",
            )
    finally:
        clear_tenant()


def main() -> bool:
    print("\n── the declaration ──")
    test_every_workspace_model_declares_its_kind()

    print("\n── under the scope it means ──")
    test_an_organization_context_scopes_the_query()

    print("\n── and under one it does not ──")
    test_a_plain_tenant_context_is_refused()
    return finish()


if __name__ == "__main__":
    run_main(main)
