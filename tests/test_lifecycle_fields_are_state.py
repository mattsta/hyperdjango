"""Gate: a lifecycle field is named ``state``.

The stage an entity is in -- moved by verbs and transitions (queued, running,
finished; active, suspended; triggered, acknowledged, resolved; draft,
published) -- was ``state`` in the job engine, dead letters, webhooks,
outcalls, messaging, deadlines and the change feed, and ``status`` in tasks
(``TaskStatus``, ``TaskInfo.status``), an organization membership
(``MembershipStatus``, ``Membership.status``), and 48 service models. One
subscription was enum ``SubscriptionStatus``, column ``state``, HTTP key
``state``, CLI key ``subscription_status`` and verb ``subscription-state``. A
reader of one subsystem could not guess the other's key.

Now the stage is ``state`` everywhere: the field and its column, its enum
``<Thing>State``, its JSON key, its query filter, its CLI argument and its
metric label. This gate holds it, over ``hyperdjango/`` and ``services/``:

* no ``Enum`` subclass is named ``*Status``;
* no ``Model`` field is named ``status`` or ``*_status``, unless it holds an
  ``int`` (an HTTP status code);
* no class attribute named ``status`` or ``*_status`` holds a ``*State`` enum
  (a lifecycle carried under the old name in a dataclass, a serializer or a
  query model).

"status" stays where it is not a lifecycle -- an HTTP status code, a doctor
check's verdict, the status timeline's status NAME, an operational verdict.
Each such enum or field is listed below by qualified name with the reason it
is not a stage.
"""

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCANNED = (ROOT / "hyperdjango", ROOT / "services")

#: ``<path>::<Class>`` of an Enum named ``*Status`` that is not a lifecycle.
#: A Model field typed with one of these is allowed under ``status``.
NOT_LIFECYCLE_ENUMS: dict[str, str] = {
    "hyperdjango/doctor/_registry.py::CheckStatus": (
        "a doctor check's verdict (pass/warn/fail/skip), produced by one run, "
        "never transitioned"
    ),
    "services/marketplace/models.py::ReceiptStatus": (
        "what became of a peer's usage receipt (taken/invalid/refused): an "
        "ingest verdict written once at insert (federation/receipts.py), "
        "never transitioned"
    ),
    "hyperdjango/sat.py::SatStatus": (
        "a solver's verdict on one formula (sat/unsat/unknown)"
    ),
    "hyperdjango/tenancy.py::TenantStatus": (
        "what a claimed tenant id names when a request is served (active, "
        "suspended, or missing -- no tenant at all): a lookup verdict, not a "
        "stage a tenant moves through"
    ),
    "hyperdjango/jobs/db.py::AssetCheckStatus": (
        "the verdict of an asset's data checks (none/pending/passed/failed), "
        "beside the asset event's own lifecycle"
    ),
    "services/hyperpager/models/status.py::ComponentStatus": (
        "a public status page's component status: an operational verdict "
        "(operational/degraded/major_outage/maintenance) the operator posts, "
        "the domain's own word, not a stage moved by verbs"
    ),
}

#: ``<path>::<Class>.<field>`` of a Model field named ``status`` that is not
#: a lifecycle and is not covered by an allowlisted enum or an ``int``.
NOT_LIFECYCLE_FIELDS: dict[str, str] = {
    "hyperdjango/timeline.py::StatusEvent.status": (
        "the status timeline's status NAME (banned, muted, suspended): the "
        "mixin's whole concept is a named status with an interval"
    ),
}

#: ``<path>::<Class>.<field>`` of a non-model attribute that holds a
#: ``*State`` enum under ``status`` because a wire schema it does not own
#: names it so.
FOREIGN_WIRE_NAMES: dict[str, str] = {
    "services/hyperpager/alertmanager.py::AlertIn.status": (
        "Alertmanager's webhook payload names an alert's firing/resolved "
        "`status`; the model mirrors that external schema"
    ),
    "services/hyperpager/alertmanager.py::NotificationIn.status": (
        "Alertmanager's webhook payload names the group's `status`"
    ),
}


def _status_name(name: str) -> bool:
    return name == "status" or name.endswith("_status")


def _annotation_names(node: ast.expr) -> set[str]:
    """The bare names an annotation mentions (``X | None`` gives ``{X}``)."""
    return {
        n.id if isinstance(n, ast.Name) else n.attr
        for n in ast.walk(node)
        if isinstance(n, ast.Name | ast.Attribute)
    } - {"None"}


def _base_names(cls: ast.ClassDef) -> set[str]:
    return {
        b.id if isinstance(b, ast.Name) else b.attr
        for b in cls.bases
        if isinstance(b, ast.Name | ast.Attribute)
    }


def _scan() -> tuple[list[str], set[str], set[str]]:
    """Every finding, plus the allowlist keys still present (enums, fields)."""
    findings: list[str] = []
    seen_enums: set[str] = set()
    seen_fields: set[str] = set()
    allowed_enum_names = {key.split("::")[1] for key in NOT_LIFECYCLE_ENUMS}
    for base in SCANNED:
        for path in shipped(base, "*.py"):
            text = read_source(path)
            if text is None:
                continue
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(text, filename=rel)
            for cls in ast.walk(tree):
                if not isinstance(cls, ast.ClassDef):
                    continue
                bases = _base_names(cls)
                key = f"{rel}::{cls.name}"
                if cls.name.endswith("Status") and any(
                    b.endswith("Enum") for b in bases
                ):
                    if key in NOT_LIFECYCLE_ENUMS:
                        seen_enums.add(key)
                    else:
                        findings.append(
                            f"{rel}:{cls.lineno} enum {cls.name}: a lifecycle "
                            f"enum is <Thing>State"
                        )
                is_model = "Model" in bases
                for stmt in cls.body:
                    if not (
                        isinstance(stmt, ast.AnnAssign)
                        and isinstance(stmt.target, ast.Name)
                        and _status_name(stmt.target.id)
                    ):
                        continue
                    field = f"{key}.{stmt.target.id}"
                    names = _annotation_names(stmt.annotation)
                    if is_model:
                        if names <= {"int"}:
                            continue  # an HTTP status code
                        if names & allowed_enum_names:
                            continue
                        if field in NOT_LIFECYCLE_FIELDS:
                            seen_fields.add(field)
                            continue
                        findings.append(
                            f"{rel}:{stmt.lineno} {cls.name}.{stmt.target.id}: a "
                            f"model's lifecycle column is `state`"
                        )
                    elif any(n.endswith("State") for n in names):
                        if field in FOREIGN_WIRE_NAMES:
                            seen_fields.add(field)
                            continue
                        findings.append(
                            f"{rel}:{stmt.lineno} {cls.name}.{stmt.target.id}: "
                            f"holds a lifecycle state under `status`"
                        )
    return findings, seen_enums, seen_fields


def test_lifecycle_fields_are_state() -> None:
    findings, _, _ = _scan()
    assert not findings, (
        "a lifecycle field is `state` and its enum <Thing>State (B22); "
        "rename it, or allowlist a non-lifecycle status with its reason:\n"
        + "\n".join(findings)
    )


def test_allowlist_has_no_stale_entries() -> None:
    _, seen_enums, seen_fields = _scan()
    stale = (
        set(NOT_LIFECYCLE_ENUMS) - seen_enums
        | set(NOT_LIFECYCLE_FIELDS) - seen_fields
        | set(FOREIGN_WIRE_NAMES) - seen_fields
    )
    assert not stale, f"allowlist entries that name nothing any more: {sorted(stale)}"


def test_the_detector_sees_a_lifecycle_status() -> None:
    """The scan's rules, on a planted source: a ``*Status`` enum, a model
    ``status`` column and a dataclass holding a ``*State`` under ``status``
    are each found; an ``int`` status and a ``state`` field are not."""
    source = (
        "class OrderStatus(Enum):\n"
        "    OPEN = 'open'\n"
        "class Order(TimestampMixin, Model):\n"
        "    status: OrderStatus = Field()\n"
        "    response_status: int | None = Field(default=None)\n"
        "    state: OrderState = Field()\n"
        "class OrderView:\n"
        "    status: OrderState\n"
        "    http_status: int\n"
    )
    tree = ast.parse(source)
    classes = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]
    enum_hits = [
        c.name
        for c in classes
        if c.name.endswith("Status") and any(b.endswith("Enum") for b in _base_names(c))
    ]
    assert enum_hits == ["OrderStatus"]
    model = next(c for c in classes if c.name == "Order")
    flagged = [
        s.target.id
        for s in model.body
        if isinstance(s, ast.AnnAssign)
        and _status_name(s.target.id)
        and not _annotation_names(s.annotation) <= {"int"}
    ]
    assert flagged == ["status"]
    view = next(c for c in classes if c.name == "OrderView")
    held = [
        s.target.id
        for s in view.body
        if isinstance(s, ast.AnnAssign)
        and _status_name(s.target.id)
        and any(n.endswith("State") for n in _annotation_names(s.annotation))
    ]
    assert held == ["status"]
