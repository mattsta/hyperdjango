"""A tenant reference written as a row reads back as itself, or is refused.

``TenantRef.as_row`` / ``TenantRef.from_row`` (``hyperdjango.tenantref``) are
how work that runs later -- a queued job, a durable task -- carries the tenant
it was enqueued under; ``context_in_tenant`` is the context it runs in. The
answer decides which rows the work reads, so the reader is strict:

- every reference round-trips to an equal one, every kind, a hierarchy and a
  slug included, through a JSON text and back (what a jsonb column does);
- a row with a key missing or extra, an id that is not an integer (a bool or
  a string is not one), a hierarchy that is not a list of integers, an
  unknown kind or a non-string slug is a ValueError naming the field;
- ``context_in_tenant`` sets the tenant in a COPY: work run in it sees the
  tenant (or none), the caller's context keeps its own;
- ``TenantRef.as_columns`` / ``TenantColumns`` -- the same reference as the
  four typed columns a table stores it in -- round-trip every reference and
  the unscoped row through the bound values and ``TenantColumns.stored``
  (what a row returns), and refuse a kind/tenant_id pair half set, an
  unscoped row carrying a hierarchy or a slug, and every mistyped stored
  value, by name.

Peak RSS: about 50 MB; every input is a few fields.
"""

# hyper-test: unit

from __future__ import annotations

import json
from collections.abc import Callable

from hyperdjango.tenantref import (
    UNSCOPED_COLUMNS,
    TenantColumns,
    TenantKind,
    TenantRef,
    context_in_tenant,
    get_tenant,
    tenant_context,
)
from hyperdjango.testkit import check, finish, run_main


def check_round_trip() -> None:
    refs = [
        TenantRef(1),
        TenantRef(42, (1, 7), TenantKind.ORGANIZATION, "acme"),
        *(TenantRef(9, (), kind, f"s-{kind.value}") for kind in TenantKind),
        TenantRef(2**31 - 1, (2**31 - 2,), TenantKind.TEAM, ""),
    ]
    for ref in refs:
        stored = json.loads(json.dumps(ref.as_row()))
        back = TenantRef.from_row(stored)
        check(
            f"{ref!r} reads back as itself",
            back == ref and back.kind is ref.kind and type(back.hierarchy) is tuple,
            repr(back),
        )


def check_refusals() -> None:
    good = TenantRef(5, (1,), TenantKind.PROJECT, "p").as_row()
    cases = {
        "not an object": [1, 2],
        "a key missing": {k: v for k, v in good.items() if k != "slug"},
        "an extra key": {**good, "extra": 1},
        "a bool id": {**good, "tenant_id": True},
        "a string id": {**good, "tenant_id": "5"},
        "a hierarchy that is not a list": {**good, "hierarchy": "1"},
        "a hierarchy holding a bool": {**good, "hierarchy": [1, False]},
        "an unknown kind": {**good, "kind": "galaxy"},
        "a non-string slug": {**good, "slug": 3},
    }
    for what, row in cases.items():
        try:
            TenantRef.from_row(row)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(f"{what} is refused by name", bool(refused), refused or "accepted")


def check_context() -> None:
    ref = TenantRef(77, (), TenantKind.ORGANIZATION, "org")
    with tenant_context(3):
        ctx = context_in_tenant(ref)
        check("the work sees the tenant it was handed", ctx.run(get_tenant) == ref)
        check("the caller keeps its own", get_tenant() == TenantRef(3))
        unscoped = context_in_tenant(None)
        check("None runs the work unscoped", unscoped.run(get_tenant) is None)
        check("and still leaves the caller's", get_tenant() == TenantRef(3))


def _refused(attempt: Callable[[], TenantRef | TenantColumns | None]) -> str:
    """The refusal ``attempt`` raised, or "" when it was accepted."""
    try:
        attempt()
    except ValueError as exc:
        return str(exc)
    return ""


def check_columns_round_trip() -> None:
    refs: list[TenantRef | None] = [
        None,
        TenantRef(1),
        TenantRef(42, (1, 7), TenantKind.ORGANIZATION, "acme"),
        *(TenantRef(9, (), kind, f"s-{kind.value}") for kind in TenantKind),
        TenantRef(2**63 - 1, (2**63 - 2, 3), TenantKind.TEAM, ""),
    ]
    for ref in refs:
        kind, tenant_id, hierarchy, slug = TenantColumns.of(ref).as_params()
        back = TenantColumns.stored(kind, tenant_id, hierarchy, slug).ref()
        same_kind = back is None or (
            ref is not None and back.kind is ref.kind and type(back.hierarchy) is tuple
        )
        check(
            f"{ref!r} reads back as itself through its columns",
            back == ref and same_kind,
            repr(back),
        )
    check("None is the unscoped row", TenantColumns.of(None) is UNSCOPED_COLUMNS)
    check(
        "a reference's columns are its fields",
        TenantRef(5, (1,), TenantKind.PROJECT, "p").as_columns()
        == TenantColumns(TenantKind.PROJECT, 5, (1,), "p"),
    )


def check_columns_refusals() -> None:
    half = {
        "a kind with no tenant_id": TenantColumns(TenantKind.ORGANIZATION, None),
        "a tenant_id with no kind": TenantColumns(None, 5),
        "an unscoped row with a hierarchy": TenantColumns(None, None, (1,)),
        "an unscoped row with a slug": TenantColumns(None, None, (), "acme"),
    }
    for what, columns in half.items():
        refused = _refused(columns.ref)
        check(f"{what} is refused by name", bool(refused), refused or "accepted")
    named = _refused(half["a kind with no tenant_id"].ref)
    check(
        "the half-set refusal names both columns",
        "kind" in named and "tenant_id" in named,
        named,
    )
    # Mistyped on purpose: each tuple is what a row could hand back.
    stored: dict[
        str,
        tuple[str | int | None, int | str | bool | None, str | list[int], str | int],
    ] = {
        "an unknown kind": ("galaxy", 5, [], ""),
        "a kind that is not text": (1, 5, [], ""),
        "a bool id": ("org", True, [], ""),
        "a string id": ("org", "5", [], ""),
        "a hierarchy that is not an array": ("org", 5, "1", ""),
        "a hierarchy holding a bool": ("org", 5, [1, False], ""),
        "a non-string slug": ("org", 5, [], 3),
    }
    for what, (kind, tenant_id, hierarchy, slug) in stored.items():
        refused = _refused(
            lambda k=kind, t=tenant_id, h=hierarchy, s=slug: TenantColumns.stored(
                k,  # type: ignore[arg-type]
                t,  # type: ignore[arg-type]
                h,  # type: ignore[arg-type]
                s,  # type: ignore[arg-type]
            )
        )
        check(
            f"a stored row with {what} is refused by name",
            bool(refused),
            refused or "accepted",
        )


def main() -> bool:
    check_round_trip()
    check_refusals()
    check_context()
    check_columns_round_trip()
    check_columns_refusals()
    return finish()


if __name__ == "__main__":
    run_main(main)
