"""Validation gate: every table with one writer says so, and only that writer
holds the handle that writes it.

``Meta.write_authority`` is what makes the generic writers (the set-based ORM
verbs, ``loaddata``, a REST ``ModelViewSet``, the admin's forms) refuse a table
whose rows have exactly one correct writer. A declaration quietly dropped from
a model re-opens every one of those writers at once and nothing fails, so this
gate pins the declarations themselves and the places that write through them:

- the set of declaring framework models, table by table, with the services
  each names, is exactly the list below — adding or removing a declarer is a
  change to this file, made on purpose;
- every declared service resolves: a dotted path that names no class or module
  would make the declaration unmeetable (no writer could ever get a handle);
- every ``authority_objects(Model, Service)`` call in the framework and the
  services names a service the model declares and lives in that service's own
  module — the handle is how the authority writes, not a way around it.

The organization layer's own source gate (``scripts/check_org_write_authority.py``)
keeps checking the instance writes (``Membership(...).save()``) the runtime
refusal does not cover; its tables are declared here like every other.
"""

import ast
import importlib
import pathlib
import sys
from types import ModuleType

import hyperdjango.audit
import hyperdjango.auth.user
import hyperdjango.billing
import hyperdjango.deadlines
import hyperdjango.generations
import hyperdjango.jws
import hyperdjango.messaging
import hyperdjango.metering
import hyperdjango.notifications
import hyperdjango.onetime
import hyperdjango.orgs.models
import hyperdjango.pricing
import hyperdjango.sequences
import hyperdjango.timeline
import hyperdjango.watermarks
from hyperdjango.models import _model_registry

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_CHECKER = "hyperdjango.auth.permissions.PermissionChecker"
_ORG = "hyperdjango.orgs.service.OrgService"
_METER = "hyperdjango.metering.MeterEngine"

# table -> (services, owned columns; empty = the whole table)
_EXPECTED: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "hyper_users": (
        (_CHECKER, "hyperdjango.auth.password_change"),
        frozenset({"is_staff", "is_superuser", "is_active", "password_hash"}),
    ),
    "hyper_groups": ((_CHECKER, _ORG), frozenset()),
    "hyper_user_groups": ((_CHECKER, _ORG), frozenset()),
    "hyper_user_permissions": ((_CHECKER,), frozenset()),
    "hyper_group_permissions": ((_CHECKER,), frozenset()),
    "hyper_object_permissions": ((_CHECKER,), frozenset()),
    "hyper_permission_rules": ((_CHECKER,), frozenset()),
    "hyper_field_permissions": ((_CHECKER,), frozenset()),
    "hyper_permissions": ((_CHECKER,), frozenset()),
    # The one audit trail: appended by record_activity / record_activities
    # (every audit writer -- PermissionChecker, the admin, OrgService -- goes
    # through them); expired rows go through the retention verbs.
    "hyper_activity_events": (
        ("hyperdjango.audit", "hyperdjango.retention"),
        frozenset(),
    ),
    # Written by notify() and the read verbs; expired by the retention sweeper.
    "hyper_notifications": (
        ("hyperdjango.notifications", "hyperdjango.retention"),
        frozenset(),
    ),
    "hyper_status_events": (
        ("hyperdjango.timeline.TimelineManager", _ORG),
        frozenset(),
    ),
    # Whether a meter records: the flag and the metering generation are
    # written together, so only the engine writes it.
    "hyper_meters": ((_METER,), frozenset({"is_active"})),
    "hyper_meter_aggregates": ((_METER,), frozenset()),
    "hyper_meter_accounts": ((_METER, "hyperdjango.orgs.metering"), frozenset()),
    "hyper_meter_quotas": ((_METER,), frozenset()),
    "hyper_meter_dimensions": ((_METER,), frozenset()),
    # A correction and its move of the aggregates are one transaction.
    "hyper_meter_corrections": ((_METER,), frozenset()),
    "hyper_meter_correction_values": ((_METER,), frozenset()),
    "hyper_charges": (("hyperdjango.billing",), frozenset()),
    "hyper_organizations": ((_ORG,), frozenset()),
    "hyper_memberships": ((_ORG,), frozenset()),
    "hyper_org_slug_aliases": ((_ORG,), frozenset()),
    "hyper_org_invites": ((_ORG,), frozenset()),
    "hyper_subscription_periods": (("hyperdjango.orgs.plans",), frozenset()),
    # A counter set back hands out numbers already taken.
    "hyper_sequences": (("hyperdjango.sequences",), frozenset()),
    "hyper_watermarks": (("hyperdjango.watermarks",), frozenset()),
    # A key's seed and window are generated together; revocation is a verb.
    "hyper_jws_keys": (("hyperdjango.jws",), frozenset()),
    # A deadline is claimed and fired in one transaction by the ledger; the
    # settled rows go through the retention verbs.
    # Contact verification and every send are the messaging module's; settled
    # deliveries go through the retention verbs.
    "hyper_contact_methods": (("hyperdjango.messaging",), frozenset()),
    "hyper_message_deliveries": (
        ("hyperdjango.messaging", "hyperdjango.retention"),
        frozenset(),
    ),
    "hyper_message_attempts": (("hyperdjango.messaging",), frozenset()),
    # An inbound message a handler acted on is recorded by the module, in the
    # handler's transaction; old receipts go through the retention verbs.
    "hyper_message_inbound": (
        ("hyperdjango.messaging", "hyperdjango.retention"),
        frozenset(),
    ),
    # A link is minted and spent by the module; expired ones by retention.
    "hyper_onetime_links": (
        ("hyperdjango.onetime", "hyperdjango.retention"),
        frozenset(),
    ),
    "hyper_deadlines": (
        ("hyperdjango.deadlines", "hyperdjango.retention"),
        frozenset(),
    ),
}

# The framework modules whose models the list above covers. A test or an
# application may declare more; those are not the framework's to pin.
_FRAMEWORK_MODULES = (
    hyperdjango.audit,
    hyperdjango.auth.user,
    hyperdjango.billing,
    hyperdjango.deadlines,
    hyperdjango.generations,
    hyperdjango.jws,
    hyperdjango.messaging,
    hyperdjango.metering,
    hyperdjango.notifications,
    hyperdjango.onetime,
    hyperdjango.orgs.models,
    hyperdjango.pricing,
    hyperdjango.sequences,
    hyperdjango.timeline,
    hyperdjango.watermarks,
)


def _declared() -> dict[str, tuple[tuple[str, ...], frozenset[str]]]:
    modules = {module.__name__ for module in _FRAMEWORK_MODULES}
    found: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {}
    for model in _model_registry.values():
        authority = model._meta.write_authority
        if authority is None or model.__module__ not in modules:
            continue
        if model._meta.proxy or model._meta.sti_type is not None:
            continue
        found[model._meta.table] = (authority.services, authority.columns)
    return found


def _resolve(path: str) -> type | ModuleType | None:
    """The class or module a declared dotted path names, or None."""
    try:
        return importlib.import_module(path)
    except ModuleNotFoundError:
        pass
    module_name, _, name = path.rpartition(".")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        return None
    value = vars(module).get(name)
    return value if isinstance(value, type) else None


def test_declaring_models_are_exactly_the_list() -> None:
    declared = _declared()
    assert declared == _EXPECTED, (
        "the framework's Meta.write_authority declarations changed:\n"
        f"  now declared but not listed: {sorted(set(declared) - set(_EXPECTED))}\n"
        f"  listed but no longer declared: {sorted(set(_EXPECTED) - set(declared))}\n"
        f"  differing: "
        f"{sorted(t for t in set(declared) & set(_EXPECTED) if declared[t] != _EXPECTED[t])}"
    )


def test_every_declared_service_resolves() -> None:
    unresolved = sorted(
        {
            path
            for services, _columns in _EXPECTED.values()
            for path in services
            if _resolve(path) is None
        }
    )
    assert not unresolved, f"declared authorities that name nothing: {unresolved}"


def _module_of(path: pathlib.Path) -> str:
    return ".".join(path.relative_to(_ROOT).with_suffix("").parts)


def _handle_calls(tree: ast.AST) -> list[tuple[int, str, str]]:
    """Every ``authority_objects(<Name>, <Name>)`` call: (line, model, service)."""
    calls: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or len(node.args) != 2:
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else None
        if name != "authority_objects":
            continue
        model, service = node.args
        if isinstance(model, ast.Name) and isinstance(service, ast.Name):
            calls.append((node.lineno, model.id, service.id))
    return calls


def _declarer_named(module: ModuleType, name: str) -> type | None:
    """The model a call in ``module`` names as ``name``, if it declares an
    authority: the class that name is bound to in that module — the one the
    call writes — so two services' same-named models are never confused, and
    a service model (imported here, not only a framework one) is judged."""
    value = vars(module).get(name)
    if isinstance(value, type) and value in _model_registry.values():
        return value if value._meta.write_authority is not None else None
    return None


def test_handles_are_held_by_their_authority() -> None:
    wrong: list[str] = []
    for root in (_ROOT / "hyperdjango", _ROOT / "services"):
        for path in sorted(shipped(root, "*.py")):
            source = read_source(path)
            if source is None or "authority_objects(" not in source:
                continue
            module = _module_of(path)
            # Importing the calling module registers every model it names,
            # a service's included.
            imported = importlib.import_module(module)
            for line, model_name, _service in _handle_calls(ast.parse(source)):
                model = _declarer_named(imported, model_name)
                if model is None:
                    wrong.append(f"{path}:{line}: {model_name} declares no authority")
                    continue
                # A class authority lives in its module; a module authority
                # is its own.
                owners = {
                    svc.rpartition(".")[0] if isinstance(_resolve(svc), type) else svc
                    for svc in model._meta.write_authority.services
                }
                if module not in owners:
                    wrong.append(
                        f"{path}:{line}: {module} writes {model_name}, whose "
                        f"authority lives in {sorted(owners)}"
                    )
    assert not wrong, "write-authority handles outside their authority:\n" + "\n".join(
        wrong
    )
