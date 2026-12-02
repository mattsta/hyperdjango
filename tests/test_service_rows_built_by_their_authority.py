"""Validation gate: in the bundled services, a row of a whole-table
``Meta.write_authority`` model is built only by its authority.

The runtime refusal (``hyperdjango.write_authority``) covers the set-based
verbs — ``update``, ``delete``, ``bulk_create``, ``bulk_update`` on the
model's own manager — and leaves instance ``save()`` open, because that is
how the authority writes one row. What keeps a second writer from writing one
row is this gate: a model instance exists only to be saved, so CONSTRUCTING
it (``Incident(...)``) outside its authority is the bypass, and so are the
manager verbs that construct and save in one call (``Incident.objects.create``,
``get_or_create``, ``update_or_create``).

Names resolve by import: a call is judged by the class the name is bound to
in the calling module, so two services' same-named models are never confused.
The module that defines the model is not a writer (it may name the class in
its own helpers); a column-scoped authority is not judged (an INSERT of such
a row stays open — a new row has no history for the owner to keep).
"""

import ast
import importlib
import pathlib
import sys
from types import ModuleType

from hyperdjango.models import Model, _model_registry

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_BUILDING_VERBS = frozenset({"create", "get_or_create", "update_or_create"})


def _module_of(path: pathlib.Path) -> str:
    return ".".join(path.relative_to(_ROOT).with_suffix("").parts)


def _owners(model: type[Model]) -> frozenset[str] | None:
    """The modules a whole-table authority lives in; None when the model
    declares none or only owns columns."""
    authority = model._meta.write_authority
    if authority is None or authority.columns:
        return None
    owners: set[str] = set()
    for service in authority.services:
        module, _, name = service.rpartition(".")
        try:
            importlib.import_module(service)
        except ModuleNotFoundError:
            owners.add(module)  # a class authority: the module it lives in
        else:
            owners.add(service)
    return frozenset(owners)


def _built_model_name(node: ast.Call) -> str | None:
    """The bare name a call builds a row of: ``Name(...)`` or
    ``Name.objects.<create verb>(...)``."""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if (
        isinstance(func, ast.Attribute)
        and func.attr in _BUILDING_VERBS
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "objects"
        and isinstance(func.value.value, ast.Name)
    ):
        return func.value.value.id
    return None


def _declarer(module: ModuleType, name: str) -> type[Model] | None:
    value = vars(module).get(name)
    if isinstance(value, type) and value in _model_registry.values():
        return value
    return None


def _model_modules() -> None:
    """Import every service's model definitions, so the registry knows each
    declaring class before any calling module is judged."""
    for path in sorted(shipped((_ROOT / "services"), "*.py")):
        parts = path.relative_to(_ROOT).with_suffix("").parts
        if "models" in parts or parts[-1] == "models":
            importlib.import_module(".".join(parts))


def _declaring_names() -> frozenset[str]:
    return frozenset(
        model.__name__
        # A snapshot: resolving an authority imports its module, which may
        # register more models.
        for model in list(_model_registry.values())
        if model.__module__.startswith("services.") and _owners(model) is not None
    )


def test_service_rows_are_built_by_their_authority() -> None:
    _model_modules()
    names = _declaring_names()
    wrong: list[str] = []
    judged = 0
    for path in sorted(shipped((_ROOT / "services"), "*.py")):
        source = read_source(path)
        if source is None:
            continue
        calls = [
            (node, name)
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call)
            and (name := _built_model_name(node)) is not None
            and name in names
        ]
        if not calls:
            continue
        module_name = _module_of(path)
        # Importing only a module that builds a declaring class by name keeps
        # the gate off the service apps' boot (their settings).
        module = importlib.import_module(module_name)
        for node, name in calls:
            model = _declarer(module, name)
            if model is None or model.__module__ == module_name:
                continue
            owners = _owners(model)
            if owners is None:
                continue
            judged += 1
            if module_name not in owners:
                wrong.append(
                    f"{path.relative_to(_ROOT)}:{node.lineno}: {module_name} "
                    f"builds a {name} row; its authority is {sorted(owners)}"
                )
    assert not wrong, "service rows built outside their authority:\n" + "\n".join(wrong)
    # The gate reads what it claims to: the services do build declared rows.
    assert judged > 0, "no construction of a declaring model was found"


def test_building_calls_are_recognised() -> None:
    def built(source: str) -> str | None:
        call = ast.parse(source).body[0].value
        assert isinstance(call, ast.Call)
        return _built_model_name(call)

    assert built("Incident(title='x')") == "Incident"
    assert built("Incident.objects.create(title='x')") == "Incident"
    assert built("Incident.objects.get_or_create(title='x')") == "Incident"
    assert built("Incident.objects.update_or_create(title='x')") == "Incident"
    assert built("Incident.objects.filter(id=1)") is None
    assert built("queue.create()") is None
    assert built("incident.save()") is None
