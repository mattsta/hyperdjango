"""Gate: a platform row that records a tenant records its KIND too.

A tenant id alone is ambiguous. ``hyperdjango.tenantref.TenantKind`` says
which id space an id names — a plain tenant's row in the tenancy layer's
table, an organization's in the organizations layer's — and the two spaces
share numbers: organization 7 and plain tenant 7 are different parties. A
table that stored ``tenant_id`` alone read them as one, so purging
organization 7's outbound calls also deleted plain tenant 7's, and a plain
tenant's request filtered by its id saw an organization's activity trail.

So every model under ``hyperdjango/`` that declares a ``tenant_id`` column
declares a ``tenant_kind`` column beside it (``TenantColumns``, or the kind
and id with a CHECK that they are NULL together), unless the id is one known
kind by construction — then it holds an entry in ``ONE_ID_SPACE`` saying why.
An entry that no longer describes a model, or whose model has since gained
the kind, fails too, so the list cannot rot.

``PENDING`` names the tables that ARE ambiguous and are not converted yet; it
is not a waiver — each entry says what is left, and the conversion deletes it.
"""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass

_SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import read_source, shipped  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PLATFORM = _ROOT / "hyperdjango"
_FIELD_CALLS = frozenset({"Field", "ModelField"})

#: "<path>:<Class>" -> why the class's tenant_id is one id space by construction.
ONE_ID_SPACE: frozendict[str, str] = frozendict(
    {
        "hyperdjango/metering.py:MeterAccount": (
            "only the organizations layer writes it (orgs.metering._upsert_account), "
            "and always with an organization id; the engine never sets it"
        ),
        "hyperdjango/timeline.py:StatusEvent": (
            "the ENTITY's tenant, copied from the entity's own tenant column: its id "
            "space is the entity model's, and every read filtering on it names the "
            "entity_type (one model)"
        ),
        "hyperdjango/tenancy.py:TenantMixin": (
            "the application model's own scope column: the model declares which kind "
            "owns its rows (the tenant_kind ClassVar), and the ORM refuses a context "
            "of another kind (TenantKindMismatch)"
        ),
    }
)

#: "<path>:<Class>" -> what is left: an ambiguous tenant_id, conversion pending.
#: Empty: the last entries, the five RBAC tables, carry tenant_kind now.
PENDING: frozendict[str, str] = frozendict({})


@dataclass(frozen=True, slots=True)
class TenantColumnsOf:
    """What one class body declares about its tenant."""

    key: str
    has_tenant_kind: bool


def _is_field_call(value: ast.expr | None) -> bool:
    if not isinstance(value, ast.Call):
        return False
    func = value.func
    name = func.id if isinstance(func, ast.Name) else ""
    if isinstance(func, ast.Attribute):
        name = func.attr
    return name in _FIELD_CALLS


def _declared(node: ast.ClassDef) -> set[str]:
    """The names this class body declares as columns (``name: T = Field(...)``)."""
    names: set[str] = set()
    for stmt in node.body:
        if (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and _is_field_call(stmt.value)
        ):
            names.add(stmt.target.id)
    return names


def _platform_classes() -> list[TenantColumnsOf]:
    found: list[TenantColumnsOf] = []
    for path in shipped(_PLATFORM, "*.py"):
        source = read_source(path)
        if source is None or "tenant_id" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.ClassDef):
                continue
            columns = _declared(node)
            if "tenant_id" not in columns:
                continue
            found.append(
                TenantColumnsOf(
                    key=f"{path.relative_to(_ROOT)}:{node.name}",
                    has_tenant_kind="tenant_kind" in columns,
                )
            )
    return found


def test_every_platform_tenant_column_carries_its_kind() -> None:
    classes = _platform_classes()
    assert classes, "the scan found no tenant_id column at all: the walk is broken"
    listed = ONE_ID_SPACE.keys() | PENDING.keys()
    bare = [c.key for c in classes if not c.has_tenant_kind and c.key not in listed]
    assert not bare, (
        "a platform model records tenant_id without tenant_kind; an id alone "
        "names no id space (an organization's 7 is not a plain tenant's 7). "
        "Store TenantColumns (or tenant_kind beside tenant_id, NULL together by "
        "CHECK) and match kind AND id in every filter and purge -- or, when the "
        "id is one kind by construction, say why in ONE_ID_SPACE:\n  "
        + "\n  ".join(bare)
    )


def test_no_entry_outlives_its_reason() -> None:
    by_key = {c.key: c for c in _platform_classes()}
    unknown = [k for k in (*ONE_ID_SPACE, *PENDING) if k not in by_key]
    assert not unknown, (
        "these entries name no platform model with a tenant_id column:\n  "
        + "\n  ".join(unknown)
    )
    converted = [k for k in (*ONE_ID_SPACE, *PENDING) if by_key[k].has_tenant_kind]
    assert not converted, (
        "these models carry tenant_kind now; delete their entries:\n  "
        + "\n  ".join(converted)
    )
